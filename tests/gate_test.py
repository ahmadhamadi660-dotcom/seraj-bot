"""Channel subscription gate: blocking, allowing, and the check button."""

from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "TEST:TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "TEST-KEY")
os.environ.setdefault("WEBHOOK_SECRET", "s3cret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402
import providers  # noqa: E402
from tests.smoke_test import FakeResp, FakeSession, fake_chat, fake_synth, fake_transcribe, msg  # noqa: E402


class GateSession(FakeSession):
    """Adds getChatMember and answerCallbackQuery, with a settable status."""

    def __init__(self, status="left", is_member=None):
        super().__init__()
        self.status = status
        self.is_member = is_member

    def post(self, url, json=None, data=None, timeout=None, **kw):
        method = url.rsplit("/", 1)[-1]
        if method == "getChatMember":
            self.calls.append((method, json, data))
            result = {"status": self.status}
            if self.is_member is not None:
                result["is_member"] = self.is_member
            return FakeResp(payload={"ok": True, "result": result})
        if method == "answerCallbackQuery":
            self.calls.append((method, json, data))
            return FakeResp(payload={"ok": True, "result": True})
        return super().post(url, json=json, data=data, timeout=timeout, **kw)

    def callbacks(self):
        return [c[1] for c in self.calls if c[0] == "answerCallbackQuery"]

    def keyboards(self):
        return [c[1].get("reply_markup") for c in self.calls if c[0] == "sendMessage"]


PROMPTS: list[str] = []


async def counting_chat(session, prompt):
    PROMPTS.append(prompt)
    return "أهلا فيك"


def reset(status="left"):
    bot.MEMORY.clear()
    bot.LAST_SEEN.clear()
    bot.LIMIT_NOTICE_SENT.clear()
    bot.CHANNEL_VERIFIED.clear()
    bot.GATE_LAST_ERROR = ""
    providers.COUNTERS = providers.DailyCounter(3)
    PROMPTS.clear()


def enable_gate(channel="@seraj_test"):
    bot.REQUIRED_CHANNEL = channel
    bot._CHANNEL_GATE_RAW = "on"
    bot.CHANNEL_INVITE_LINK = ""


def disable_gate():
    bot.REQUIRED_CHANNEL = ""
    bot._CHANNEL_GATE_RAW = ""


async def main() -> int:
    providers.chat = counting_chat
    providers.transcribe = fake_transcribe
    bot.synthesize = fake_synth
    failures = []

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {detail}"))
        if not cond:
            failures.append(name)

    # 1. gate off: no membership call at all
    reset(); disable_gate()
    s = GateSession()
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("gate off -> no getChatMember", s.count("getChatMember") == 0, s.calls)
    check("gate off -> normal reply", len(PROMPTS) == 1, PROMPTS)

    # 2. gate on, not subscribed: blocked, told to subscribe, no model call
    reset(); enable_gate()
    s = GateSession(status="left")
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("not subscribed -> model not called", PROMPTS == [], PROMPTS)
    check("not subscribed -> one message", s.count("sendMessage") == 1, s.sent_texts())
    kb = s.keyboards()[0] or {}
    buttons = [b for row in kb.get("inline_keyboard", []) for b in row]
    check("gate message has subscribe link", any(b.get("url") == "https://t.me/seraj_test" for b in buttons), buttons)
    check("gate message has check button", any(b.get("callback_data") == "checksub" for b in buttons), buttons)
    check("gate text names the channel", "@seraj_test" in s.sent_texts()[0], s.sent_texts())

    # 3. subscribed member passes
    reset(); enable_gate()
    s = GateSession(status="member")
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("member -> answered", len(PROMPTS) == 1, PROMPTS)
    check("member -> cached", bot.CHANNEL_VERIFIED.get(555, 0) > 0, bot.CHANNEL_VERIFIED)

    # 4. second message inside the cache window: no second membership call
    await bot.handle_update(s, {"message": msg(text="مرحبا مرة تانية")})
    check("cache -> one membership call only", s.count("getChatMember") == 1, s.count("getChatMember"))

    # 5. administrator and creator count as subscribed
    for status in ("administrator", "creator"):
        reset(); enable_gate()
        s = GateSession(status=status)
        await bot.handle_update(s, {"message": msg(text="مرحبا")})
        check(f"{status} allowed", len(PROMPTS) == 1, PROMPTS)

    # 6. restricted with is_member true counts, false does not
    reset(); enable_gate()
    s = GateSession(status="restricted", is_member=True)
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("restricted+member allowed", len(PROMPTS) == 1, PROMPTS)
    reset(); enable_gate()
    s = GateSession(status="restricted", is_member=False)
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("restricted+not member blocked", PROMPTS == [], PROMPTS)

    # 7. the check button after subscribing lets them in
    reset(); enable_gate()
    s = GateSession(status="member")
    cq = {"id": "cq1", "from": {"id": 555}, "data": "checksub",
          "message": {"message_id": 5, "chat": {"id": 555, "type": "private"}}}
    await bot.handle_update(s, {"callback_query": cq})
    check("callback answered", s.count("answerCallbackQuery") == 1, s.calls)
    check("callback says thanks", s.sent_texts() and s.sent_texts()[0] == bot.prompts.SUBSCRIBE_OK, s.sent_texts())
    check("callback caches verification", bot.CHANNEL_VERIFIED.get(555, 0) > 0, bot.CHANNEL_VERIFIED)

    # 8. the check button while still not subscribed: alert, no welcome
    reset(); enable_gate()
    s = GateSession(status="left")
    await bot.handle_update(s, {"callback_query": cq})
    cb = s.callbacks()[0]
    check("callback alert when not subscribed", cb.get("show_alert") is True, cb)
    check("callback says still not subscribed", cb.get("text") == bot.prompts.SUBSCRIBE_STILL, cb)
    check("callback sends no welcome", s.sent_texts() == [], s.sent_texts())

    # 9. getChatMember failure fails open and records the error
    reset(); enable_gate()
    class BrokenGate(GateSession):
        def post(self, url, json=None, data=None, timeout=None, **kw):
            if url.endswith("getChatMember"):
                self.calls.append(("getChatMember", json, data))
                return FakeResp(payload={"ok": False, "description": "Bad Request: chat not found"})
            return super().post(url, json=json, data=data, timeout=timeout, **kw)
    s = BrokenGate()
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    check("check failure -> fails open", len(PROMPTS) == 1, PROMPTS)
    check("check failure -> error recorded", "chat not found" in bot.GATE_LAST_ERROR, bot.GATE_LAST_ERROR)

    # 10. gate applies to voice notes too
    reset(); enable_gate()
    s = GateSession(status="left")
    await bot.handle_update(s, {"message": msg(voice=True)})
    check("voice blocked too", s.count("getFile") == 0 and PROMPTS == [], s.calls)

    # 11. private channel with no invite link: check button only
    reset(); enable_gate("-1001234567890")
    s = GateSession(status="left")
    await bot.handle_update(s, {"message": msg(text="مرحبا")})
    buttons = [b for row in (s.keyboards()[0] or {}).get("inline_keyboard", []) for b in row]
    check("private channel -> no broken url", all("url" not in b for b in buttons), buttons)
    check("private channel -> check button present", any(b.get("callback_data") == "checksub" for b in buttons), buttons)

    disable_gate()
    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
