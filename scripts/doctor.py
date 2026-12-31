#!/usr/bin/env python3
"""First-run health check with your real keys. No Telegram webhook needed.

Checks, in order:
  1. environment variables are present
  2. Telegram accepts the bot token (getMe)
  3. Gemini answers a one-line text prompt
  4. edge-tts produces Arabic audio
  5. Gemini transcribes that same audio  (proves the whole voice path)

    set -a; source .env; set +a
    python scripts/doctor.py
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp  # noqa: E402

import bot  # noqa: E402
import providers  # noqa: E402

SAMPLE = "مرحبا، هاد اختبار للصوت. إذا سمعت هالجملة منيح، كل شي شغال."


def ok(name: str, detail: str = "") -> None:
    print(f"  OK    {name}{('  ' + detail) if detail else ''}")


def bad(name: str, detail: str = "") -> None:
    print(f"  FAIL  {name}{('  ' + detail) if detail else ''}")


async def main() -> int:
    failures = 0
    print("environment")
    for key in ("TELEGRAM_BOT_TOKEN", "GEMINI_API_KEY", "WEBHOOK_SECRET"):
        value = os.getenv(key, "").strip()
        if value:
            ok(key, f"({len(value)} chars)")
        else:
            bad(key, "missing")
            failures += 1
    if failures:
        print("\nFill these in .env first (see .env.example).")
        return 1

    async with aiohttp.ClientSession() as session:
        print("telegram")
        me = await bot.tg_call(session, "getMe")
        if me and me.get("ok"):
            ok("getMe", "@" + me["result"].get("username", "?"))
        else:
            bad("getMe", str(me)[:200])
            failures += 1

        print("gemini text")
        try:
            reply = await providers.chat(session, "جاوب بكلمة وحدة: جاهز")
            ok("chat", reply[:80])
        except providers.QuotaExhausted as exc:
            bad("chat", f"out of free quota today: {exc}")
            failures += 1
        except Exception as exc:  # noqa: BLE001
            bad("chat", str(exc)[:300])
            failures += 1

        print("edge-tts")
        audio = b""
        try:
            audio = await bot.synthesize(SAMPLE, bot.TTS_VOICE)
            ok("synthesize", f"{len(audio)} bytes, voice {bot.TTS_VOICE}")
        except Exception as exc:  # noqa: BLE001
            bad("synthesize", str(exc)[:300])
            failures += 1

        print("gemini transcription")
        if audio:
            try:
                text = await providers.transcribe(session, audio, "audio/mpeg")
                ok("transcribe", (text or "(empty)")[:120])
                if not text:
                    failures += 1
            except providers.QuotaExhausted as exc:
                bad("transcribe", f"out of free quota today: {exc}")
                failures += 1
            except Exception as exc:  # noqa: BLE001
                bad("transcribe", str(exc)[:300])
                failures += 1
        else:
            print("  SKIP  transcribe (no audio)")

    print()
    if failures:
        print(f"{failures} check(s) failed. Paste the FAIL lines back for debugging.")
        return 1
    print("All good. Deploy, set the webhook, and message the bot.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
