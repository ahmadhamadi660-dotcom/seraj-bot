"""Offline smoke test: no network, no API keys, no Telegram.

Drives the real handlers with a fake HTTP session so routing, memory, quota
handling and voice/text symmetry are all exercised.

    python tests/smoke_test.py
"""

from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "TEST:TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "TEST-KEY")
os.environ.setdefault("WEBHOOK_SECRET", "s3cret")
os.environ.setdefault("SEND_TRANSCRIPT", "false")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
import providers  # noqa: E402


class FakeResp:
    def __init__(self, status=200, payload=None, body=b""):
        self.status = status
        self._payload = payload or {}
        self._body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload

    async def text(self):
        return str(self._payload)

    async def read(self):
        return self._body


class FakeSession:
    """Records every Telegram call and fakes file download."""

    def __init__(self):
        self.calls = []

    def post(self, url, json=None, data=None, timeout=None, **kw):
        method = url.rsplit("/", 1)[-1]
        self.calls.append((method, json, data))
        if method == "getFile":
            return FakeResp(payload={"ok": True, "result": {"file_path": "voice/file_1.oga"}})
        if method == "sendMessage":
            return FakeResp(payload={"ok": True, "result": {"message_id": 1}})
        if method == "sendVoice":
            return FakeResp(payload={"ok": True, "result": {"message_id": 2}})
        return FakeResp(payload={"ok": True, "result": {}})

    def get(self, url, timeout=None, **kw):
        return FakeResp(body=b"OggS\x00fake-opus-bytes")

    async def close(self):
        return None

    def sent_texts(self):
        return [c[1]["text"] for c in self.calls if c[0] == "sendMessage"]

    def count(self, method):
        return sum(1 for c in self.calls if c[0] == method)


PROMPTS: list[str] = []


async def fake_chat(session, prompt):
    PROMPTS.append(prompt)
    return "تمام، سمعتك. شو بدك تعمل اليوم؟"


async def fake_transcribe(session, audio, mime="audio/ogg"):
    assert audio == b"OggS\x00fake-opus-bytes", "audio bytes not passed through"
    return "مرحبا كيفك"


async def fake_synth(text, voice):
    return b"ID3fake-mp3-bytes"


def msg(text=None, voice=None, chat_type="private", uid=555, duration=5):
    m = {"message_id": 10, "chat": {"id": uid, "type": chat_type}, "from": {"id": uid}}
    if text is not None:
        m["text"] = text
    if voice is not None:
        m["voice"] = {"file_id": "FILEID", "duration": duration, "mime_type": "audio/ogg"}
    return m


def reset():
    bot.MEMORY.clear()
    bot.LAST_SEEN.clear()
    bot.LIMIT_NOTICE_SENT.clear()
    providers.COUNTERS = providers.DailyCounter(3)
    PROMPTS.clear()


async def main() -> int:
    providers.chat = fake_chat
    providers.transcribe = fake_transcribe
    bot.synthesize = fake_synth
    failures = []

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {detail}"))
        if not cond:
            failures.append(name)

    # 1. text in, text out
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="شو أخبارك؟")})
    check("text -> sendMessage", s.count("sendMessage") == 1, s.calls)
    check("text -> no voice reply", s.count("sendVoice") == 0)
    check("text -> reply body", "سمعتك" in s.sent_texts()[0], s.sent_texts())
    check("text -> memory written", len(bot.MEMORY[555]) == 2, bot.MEMORY)

    # 2. voice in, voice out
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(voice=True)})
    check("voice -> getFile", s.count("getFile") == 1, s.calls)
    check("voice -> sendVoice", s.count("sendVoice") == 1, s.calls)
    check("voice -> no text reply", s.count("sendMessage") == 0, s.sent_texts())
    check("voice -> transcript in memory", bot.MEMORY[555][0][1] == "مرحبا كيفك", bot.MEMORY)

    # 3. memory reaches the model prompt
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="اسمي أحمد")})
    await bot.handle_update(s, {"message": msg(text="شو اسمي؟")})
    check("memory -> second prompt has history", "اسمي أحمد" in PROMPTS[-1], PROMPTS[-1][:200])

    # 4. global reply ceiling: one plain message, then silence
    reset()
    providers.DAILY_LLM_LIMIT = 0
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    await bot.handle_update(s, {"message": msg(text="مرحبا مرة تانية")})
    check("ceiling -> limit message sent once", s.count("sendMessage") == 1, s.sent_texts())
    check("ceiling -> correct wording", s.sent_texts()[0] == bot.prompts.LIMIT_MESSAGE, s.sent_texts())
    check("ceiling -> no model call", PROMPTS == [], PROMPTS)
    providers.DAILY_LLM_LIMIT = 5000

    # 5. all models used up (provider-side quota) -> limit message
    reset()
    async def out_of_quota(session, prompt):
        raise providers.QuotaExhausted("all used up")
    providers.chat = out_of_quota
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("chain exhausted -> limit message", s.sent_texts() == [bot.prompts.LIMIT_MESSAGE], s.sent_texts())
    providers.chat = fake_chat

    # 6. STT quota exhausted on a voice note
    reset()
    providers.DAILY_STT_LIMIT = 0
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(voice=True)})
    check("stt ceiling -> limit message", s.count("sendMessage") == 1, s.sent_texts())
    check("stt ceiling -> no sendVoice", s.count("sendVoice") == 0)
    providers.DAILY_STT_LIMIT = 700

    # 7. per-user cap
    reset()
    providers.DAILY_PER_USER_LIMIT = 1
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="واحد")})
    await bot.handle_update(s, {"message": msg(text="تنين")})
    check("user cap -> second message blocked", s.sent_texts()[-1] == bot.prompts.USER_LIMIT_MESSAGE, s.sent_texts())
    providers.DAILY_PER_USER_LIMIT = 150

    # 8. long voice note refused before any API call
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(voice=True, duration=600)})
    check("long voice -> refused", s.sent_texts() == [bot.prompts.VOICE_TOO_LONG_MESSAGE], s.sent_texts())
    check("long voice -> no getFile", s.count("getFile") == 0)

    # 9. group chats ignored
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="مرحبا", chat_type="group")})
    check("group chat ignored", s.calls == [], s.calls)

    # 10. TTS failure falls back to text
    reset()
    async def broken_synth(text, voice):
        raise RuntimeError("edge-tts 403")
    bot.synthesize = broken_synth
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(voice=True)})
    check("tts failure -> text fallback", s.count("sendMessage") == 1 and s.count("sendVoice") == 0, s.calls)
    bot.synthesize = fake_synth

    # 11. /start does not call the model
    reset()
    s = FakeSession()
    await bot.handle_update(s, {"message": msg(text="/start")})
    check("/start -> greeting only", s.count("sendMessage") == 1 and PROMPTS == [], PROMPTS)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
