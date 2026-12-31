"""Telegram assistant: text and voice in, text and voice out, on free tiers only.

Flow
  Telegram webhook -> this server -> providers.py (Gemini / Groq / Cloudflare)
                                  -> edge-tts (free) -> Telegram

providers.py owns the model chain and the per-model daily counters; this file owns
Telegram, speech output, conversation memory and the web server.

Run:  python bot.py        (needs TELEGRAM_BOT_TOKEN and GEMINI_API_KEY)
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections import deque

import aiohttp
from aiohttp import web
import edge_tts

import prompts
import providers

# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
PORT = _int("PORT", 8080)

TELEGRAM_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TELEGRAM_FILE = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

# edge-tts voices. ar-SY-LaithNeural (male), ar-SY-AmanyNeural (female).
TTS_VOICE = os.getenv("TTS_VOICE", "ar-SY-LaithNeural").strip()
TTS_FALLBACK_VOICE = os.getenv("TTS_FALLBACK_VOICE", "ar-SY-AmanyNeural").strip()
TTS_RATE = os.getenv("TTS_RATE", "+0%").strip()

# Conversation memory: last N exchanges per user, RAM only.
MAX_HISTORY_TURNS = _int("MAX_HISTORY_TURNS", 6)
MEMORY_IDLE_SECONDS = _int("MEMORY_IDLE_SECONDS", 3 * 60 * 60)

VOICE_MAX_SECONDS = _int("VOICE_MAX_SECONDS", 180)
MAX_INPUT_CHARS = _int("MAX_INPUT_CHARS", 4000)
MAX_VOICE_REPLY_CHARS = _int("MAX_VOICE_REPLY_CHARS", 900)
MAX_TEXT_REPLY_CHARS = 3800

# Empty = anyone can use the bot. Comma-separated Telegram user ids = only them.
ALLOWED_USER_IDS = {
    int(x) for x in os.getenv("ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x.strip().isdigit()
}

SEND_TRANSCRIPT = os.getenv("SEND_TRANSCRIPT", "false").lower() in {"1", "true", "yes"}

# --- channel subscription gate ---------------------------------------------
# REQUIRED_CHANNEL: @username or numeric id (-100...). Empty means no gate.
# CHANNEL_GATE: "off" disables the gate without touching REQUIRED_CHANNEL.
# The bot must be an admin in that channel, otherwise getChatMember fails.
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "").strip()
CHANNEL_INVITE_LINK = os.getenv("CHANNEL_INVITE_LINK", "").strip()
_CHANNEL_GATE_RAW = os.getenv("CHANNEL_GATE", "").strip().lower()
CHANNEL_VERIFY_TTL = _int("CHANNEL_VERIFY_TTL", 300)
CHANNEL_VERIFIED: dict[int, float] = {}
GATE_LAST_ERROR: str = ""


def gate_enabled() -> bool:
    if _CHANNEL_GATE_RAW in {"off", "0", "false", "no"}:
        return False
    if _CHANNEL_GATE_RAW in {"on", "1", "true", "yes"}:
        return bool(REQUIRED_CHANNEL)
    return bool(REQUIRED_CHANNEL)


def channel_link() -> str:
    if CHANNEL_INVITE_LINK:
        return CHANNEL_INVITE_LINK
    if not REQUIRED_CHANNEL:
        return ""
    if REQUIRED_CHANNEL.startswith("@"):
        return "https://t.me/" + REQUIRED_CHANNEL[1:]
    if REQUIRED_CHANNEL.lstrip("-").isdigit():
        return ""  # private channel: needs CHANNEL_INVITE_LINK
    return "https://t.me/" + REQUIRED_CHANNEL

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("assistant")


# --------------------------------------------------------------------------
# Per-user memory (RAM only, gone on restart)
# --------------------------------------------------------------------------

MEMORY: dict[int, deque] = {}
LAST_SEEN: dict[int, float] = {}


def remember(user_id: int, role: str, text: str) -> None:
    turns = MEMORY.setdefault(user_id, deque(maxlen=MAX_HISTORY_TURNS * 2))
    turns.append((role, text))
    LAST_SEEN[user_id] = time.time()


def build_prompt(user_id: int, message: str) -> str:
    turns = list(MEMORY.get(user_id, ()))
    if not turns:
        return message
    lines = []
    for role, text in turns:
        speaker = "المستخدم" if role == "user" else "أنت"
        lines.append(f"{speaker}: {text}")
    lines.append(f"المستخدم: {message}")
    lines.append("أنت:")
    return "\n".join(lines)


def forget_idle() -> None:
    now = time.time()
    for uid, seen in list(LAST_SEEN.items()):
        if now - seen > MEMORY_IDLE_SECONDS:
            MEMORY.pop(uid, None)
            LAST_SEEN.pop(uid, None)


# --------------------------------------------------------------------------
# Telegram helpers
# --------------------------------------------------------------------------


async def tg_call(session: aiohttp.ClientSession, method: str, **kwargs):
    for attempt in range(3):
        try:
            async with session.post(f"{TELEGRAM_API}/{method}", timeout=aiohttp.ClientTimeout(total=60), **kwargs) as resp:
                data = await resp.json(content_type=None)
                if resp.status == 429:
                    retry_after = int((data.get("parameters") or {}).get("retry_after", 2))
                    log.warning("telegram 429 on %s, sleeping %ss", method, retry_after)
                    await asyncio.sleep(retry_after + 1)
                    continue
                if not data.get("ok"):
                    log.error("telegram %s failed: %s", method, str(data)[:300])
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.warning("telegram %s error (attempt %d): %s", method, attempt + 1, exc)
            await asyncio.sleep(1 + attempt)
    return None


async def send_text(session, chat_id: int, text: str, reply_to: int | None = None,
                    reply_markup: dict | None = None) -> None:
    text = text.strip() or prompts.ERROR_MESSAGE
    for i in range(0, len(text), MAX_TEXT_REPLY_CHARS):
        chunk = text[i : i + MAX_TEXT_REPLY_CHARS]
        payload = {"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True}
        if reply_to and i == 0:
            payload["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        if reply_markup and i == 0:
            payload["reply_markup"] = reply_markup
        await tg_call(session, "sendMessage", json=payload)


async def synthesize(text: str, voice: str) -> bytes:
    """edge-tts -> MP3 bytes. Telegram accepts MP3 in sendVoice as-is."""
    communicate = edge_tts.Communicate(text, voice, rate=TTS_RATE)
    buffer = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            buffer.extend(chunk["data"])
    if not buffer:
        raise RuntimeError("edge-tts returned no audio")
    return bytes(buffer)


async def send_voice(session, chat_id: int, text: str, reply_to: int | None = None) -> bool:
    spoken = text.strip()
    if not spoken:
        return False
    if len(spoken) > MAX_VOICE_REPLY_CHARS:
        spoken = spoken[:MAX_VOICE_REPLY_CHARS].rsplit(" ", 1)[0] + "."
    try:
        audio = await synthesize(spoken, TTS_VOICE)
    except Exception as exc:  # noqa: BLE001 - any TTS failure falls back to text
        log.warning("tts failed with %s (%s), trying fallback voice", TTS_VOICE, exc)
        try:
            audio = await synthesize(spoken, TTS_FALLBACK_VOICE)
        except Exception as exc2:  # noqa: BLE001
            log.error("tts fallback failed too: %s", exc2)
            return False

    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    form.add_field("voice", audio, filename="reply.mp3", content_type="audio/mpeg")
    if reply_to:
        form.add_field("reply_parameters", '{"message_id": %d, "allow_sending_without_reply": true}' % reply_to)
    result = await tg_call(session, "sendVoice", data=form)
    return bool(result and result.get("ok"))


# --------------------------------------------------------------------------
# Channel subscription gate
# --------------------------------------------------------------------------


async def is_subscribed(session, user_id: int) -> bool | None:
    """True if subscribed, False if not, None if the check itself failed."""
    global GATE_LAST_ERROR
    result = await tg_call(session, "getChatMember", json={"chat_id": REQUIRED_CHANNEL, "user_id": user_id})
    if not result or not result.get("ok"):
        GATE_LAST_ERROR = str((result or {}).get("description") or "getChatMember failed")[:200]
        log.error("getChatMember failed for %s in %s: %s", user_id, REQUIRED_CHANNEL, GATE_LAST_ERROR)
        return None
    status = (result.get("result") or {}).get("status")
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool((result.get("result") or {}).get("is_member"))
    return False


async def gate_allows(session, user_id: int) -> bool:
    """Cached membership check. Fails open if Telegram cannot answer, so a
    misconfigured channel never bricks the bot; the error is logged and shown
    on /health instead."""
    if not gate_enabled():
        return True
    seen = CHANNEL_VERIFIED.get(user_id, 0)
    if time.time() - seen < CHANNEL_VERIFY_TTL:
        return True
    subscribed = await is_subscribed(session, user_id)
    if subscribed is None:
        return True
    if subscribed:
        CHANNEL_VERIFIED[user_id] = time.time()
        return True
    CHANNEL_VERIFIED.pop(user_id, None)
    return False


def gate_markup() -> dict:
    rows = []
    link = channel_link()
    if link:
        rows.append([{"text": "اشترك بالقناة", "url": link}])
    rows.append([{"text": "تحقق من الاشتراك", "callback_data": "checksub"}])
    return {"inline_keyboard": rows}


async def send_gate(session, chat_id: int, user_id: int) -> None:
    name = REQUIRED_CHANNEL if REQUIRED_CHANNEL.startswith("@") else "القناة"
    text = prompts.SUBSCRIBE_REQUIRED.format(channel=name)
    await send_text(session, chat_id, text, reply_markup=gate_markup())


async def handle_callback(session, cq: dict) -> None:
    cq_id = cq.get("id")
    user_id = int((cq.get("from") or {}).get("id") or 0)
    message = cq.get("message") or {}
    chat_id = (message.get("chat") or {}).get("id")
    data = cq.get("data") or ""

    if data != "checksub" or not gate_enabled():
        await tg_call(session, "answerCallbackQuery", json={"callback_query_id": cq_id})
        return

    subscribed = await is_subscribed(session, user_id)
    if subscribed is None:
        await tg_call(session, "answerCallbackQuery",
                      json={"callback_query_id": cq_id, "text": prompts.SUBSCRIBE_CHECK_FAILED, "show_alert": True})
        return
    if subscribed:
        CHANNEL_VERIFIED[user_id] = time.time()
        await tg_call(session, "answerCallbackQuery", json={"callback_query_id": cq_id, "text": "تم"})
        if chat_id:
            await send_text(session, chat_id, prompts.SUBSCRIBE_OK)
    else:
        CHANNEL_VERIFIED.pop(user_id, None)
        await tg_call(session, "answerCallbackQuery",
                      json={"callback_query_id": cq_id, "text": prompts.SUBSCRIBE_STILL, "show_alert": True})


# --------------------------------------------------------------------------
# Quota notices
# --------------------------------------------------------------------------

LIMIT_NOTICE_SENT: set[tuple[str, int]] = set()


async def tell_limit_once(session, chat_id: int, user_id: int, text: str) -> None:
    key = (str(providers.COUNTERS.today()), user_id)
    if key in LIMIT_NOTICE_SENT:
        return
    LIMIT_NOTICE_SENT.add(key)
    await send_text(session, chat_id, text)


# --------------------------------------------------------------------------
# Message handlers
# --------------------------------------------------------------------------


async def handle_text(session, msg: dict, user_id: int, chat_id: int, text: str) -> None:
    text = text.strip()[:MAX_INPUT_CHARS]
    if not text:
        return
    if not providers.user_budget_left(user_id):
        await tell_limit_once(session, chat_id, user_id, prompts.USER_LIMIT_MESSAGE)
        return
    if not providers.llm_budget_left():
        await tell_limit_once(session, chat_id, user_id, prompts.LIMIT_MESSAGE)
        return

    providers.spend_user(user_id)
    prompt = build_prompt(user_id, text)
    try:
        reply = await providers.chat(session, prompt)
    except providers.QuotaExhausted:
        await tell_limit_once(session, chat_id, user_id, prompts.LIMIT_MESSAGE)
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("chat failed: %s", exc)
        await send_text(session, chat_id, prompts.ERROR_MESSAGE)
        return

    remember(user_id, "user", text)
    remember(user_id, "assistant", reply)
    await send_text(session, chat_id, reply, reply_to=msg.get("message_id"))


async def handle_voice(session, msg: dict, user_id: int, chat_id: int) -> None:
    voice = msg["voice"]
    duration = int(voice.get("duration") or 0)
    if duration > VOICE_MAX_SECONDS:
        await send_text(session, chat_id, prompts.VOICE_TOO_LONG_MESSAGE)
        return
    if not providers.user_budget_left(user_id):
        await tell_limit_once(session, chat_id, user_id, prompts.USER_LIMIT_MESSAGE)
        return
    if not providers.stt_budget_left() or not providers.llm_budget_left():
        await tell_limit_once(session, chat_id, user_id, prompts.LIMIT_MESSAGE)
        return

    file_info = await tg_call(session, "getFile", json={"file_id": voice["file_id"]})
    file_path = ((file_info or {}).get("result") or {}).get("file_path")
    if not file_path:
        log.error("getFile gave no file_path")
        await send_text(session, chat_id, prompts.STT_FAILED_MESSAGE)
        return

    try:
        async with session.get(f"{TELEGRAM_FILE}/{file_path}", timeout=aiohttp.ClientTimeout(total=90)) as resp:
            if resp.status != 200:
                raise RuntimeError(f"download {resp.status}")
            audio = await resp.read()
    except Exception as exc:  # noqa: BLE001
        log.error("voice download failed: %s", exc)
        await send_text(session, chat_id, prompts.STT_FAILED_MESSAGE)
        return

    try:
        transcript = await providers.transcribe(session, audio, voice.get("mime_type") or "audio/ogg")
    except providers.QuotaExhausted:
        await tell_limit_once(session, chat_id, user_id, prompts.LIMIT_MESSAGE)
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("transcription failed: %s", exc)
        await send_text(session, chat_id, prompts.STT_FAILED_MESSAGE)
        return

    if not transcript:
        await send_text(session, chat_id, prompts.STT_FAILED_MESSAGE)
        return
    log.info("transcript (%d chars): %s", len(transcript), transcript[:120])

    if SEND_TRANSCRIPT:
        await send_text(session, chat_id, f"(سمعتك: {transcript})")

    providers.spend_user(user_id)
    prompt = build_prompt(user_id, transcript)
    try:
        reply = await providers.chat(session, prompt)
    except providers.QuotaExhausted:
        await tell_limit_once(session, chat_id, user_id, prompts.LIMIT_MESSAGE)
        return
    except Exception as exc:  # noqa: BLE001
        log.exception("chat failed: %s", exc)
        await send_text(session, chat_id, prompts.ERROR_MESSAGE)
        return

    remember(user_id, "user", transcript)
    remember(user_id, "assistant", reply)

    if providers.tts_budget_left():
        providers.COUNTERS.add("tts")
        ok = await send_voice(session, chat_id, reply, reply_to=msg.get("message_id"))
        if ok:
            return
        log.warning("voice reply failed, sending text instead")
    await send_text(session, chat_id, reply, reply_to=msg.get("message_id"))


async def handle_update(session, update: dict) -> None:
    if "callback_query" in update:
        await handle_callback(session, update["callback_query"])
        return
    msg = update.get("message") or update.get("edited_message")
    if not isinstance(msg, dict):
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    if chat_id is None:
        return
    if chat.get("type") != "private":
        return
    user_id = int((msg.get("from") or {}).get("id") or chat_id)
    if ALLOWED_USER_IDS and user_id not in ALLOWED_USER_IDS:
        log.info("ignoring user %s (not in ALLOWED_USER_IDS)", user_id)
        return

    forget_idle()

    if gate_enabled() and not await gate_allows(session, user_id):
        await send_gate(session, chat_id, user_id)
        return

    if "voice" in msg:
        await handle_voice(session, msg, user_id, chat_id)
    elif "text" in msg:
        text = msg["text"]
        if text.startswith("/start"):
            await send_text(session, chat_id, "هلا. اكتبلي أو ابعتلي رسالة صوتية، وبجاوبك بنفس الطريقة.")
            return
        if text.startswith("/usage"):
            st = providers.status()
            lines = [f"اليوم {st['day']}: {st['llm']['used']} رد من {st['llm']['limit']}, "
                     f"{st['stt']['used']} رسالة صوتية من {st['stt']['limit']}."]
            for m in st["chat_models"]:
                lines.append(f"{m['model']}: {m['used']}/{m['limit']}")
            await send_text(session, chat_id, "\n".join(lines))
            return
        await handle_text(session, msg, user_id, chat_id, text)


# --------------------------------------------------------------------------
# Web server
# --------------------------------------------------------------------------


async def webhook(request: web.Request) -> web.Response:
    secret_in_path = request.match_info.get("secret", "")
    if WEBHOOK_SECRET and secret_in_path != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")
    header_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if WEBHOOK_SECRET and header_secret and header_secret != WEBHOOK_SECRET:
        return web.Response(status=403, text="forbidden")

    try:
        update = await request.json()
    except Exception:  # noqa: BLE001
        return web.Response(status=400, text="bad json")

    session: aiohttp.ClientSession = request.app["session"]
    asyncio.create_task(_process(session, update))
    return web.Response(text="ok")


async def _process(session, update: dict) -> None:
    try:
        await handle_update(session, update)
    except Exception as exc:  # noqa: BLE001
        log.exception("update failed: %s", exc)


async def health(_request: web.Request) -> web.Response:
    payload = providers.status()
    payload["ok"] = True
    payload["memory_users"] = len(MEMORY)
    payload["channel_gate"] = {
        "enabled": gate_enabled(),
        "channel": REQUIRED_CHANNEL or None,
        "link": channel_link() or None,
        "verified_users": len(CHANNEL_VERIFIED),
        "last_error": GATE_LAST_ERROR or None,
    }
    return web.json_response(payload)


async def on_startup(app: web.Application) -> None:
    app["session"] = aiohttp.ClientSession()


async def on_cleanup(app: web.Application) -> None:
    session = app.get("session")
    if session is not None and hasattr(session, "close"):
        await session.close()


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_post("/webhook/{secret}", webhook)
    app.router.add_post("/webhook", webhook)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", BOT_TOKEN), ("GEMINI_API_KEY", GEMINI_API_KEY)) if not v]
    if missing:
        raise SystemExit(f"missing environment variables: {', '.join(missing)}")
    if not WEBHOOK_SECRET:
        log.warning("WEBHOOK_SECRET is empty; the webhook path is guessable. Set it in production.")
    st = providers.status()
    log.info("starting on port %s", PORT)
    log.info("providers configured: %s", st["providers_configured"])
    for m in st["chat_models"]:
        log.info("  chat %s cap %s", m["model"], m["limit"])
    for m in st["stt_models"]:
        log.info("  stt  %s cap %s", m["model"], m["limit"])
    log.info("daily ceilings: %s replies, %s voice notes, %s spoken", st["llm"]["limit"], st["stt"]["limit"], st["tts"]["limit"])
    log.info("channel gate: %s (%s)", "on" if gate_enabled() else "off", REQUIRED_CHANNEL or "no channel set")
    web.run_app(create_app(), host="0.0.0.0", port=PORT)


if __name__ == "__main__":
    main()
