"""HTTP-layer test: webhook routing, secret check, health endpoint."""

from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("TELEGRAM_BOT_TOKEN", "TEST:TOKEN")
os.environ.setdefault("GEMINI_API_KEY", "TEST-KEY")
os.environ.setdefault("WEBHOOK_SECRET", "s3cret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from aiohttp.test_utils import TestClient, TestServer  # noqa: E402

import bot  # noqa: E402
import providers  # noqa: E402
from tests.smoke_test import FakeSession, fake_chat, fake_synth, fake_transcribe, msg  # noqa: E402


async def main() -> int:
    providers.chat = fake_chat
    providers.transcribe = fake_transcribe
    bot.synthesize = fake_synth
    bot.MEMORY.clear()
    providers.COUNTERS = providers.DailyCounter(3)

    app = bot.create_app()
    failures = []

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {detail}"))
        if not cond:
            failures.append(name)

    async with TestClient(TestServer(app)) as client:
        await app["session"].close()
        app["session"] = FakeSession()

        resp = await client.get("/health")
        body = await resp.json()
        check("health 200", resp.status == 200, resp.status)
        check("health has limits", body["llm"]["limit"] == providers.DAILY_LLM_LIMIT, body.get("llm"))
        check("health lists models", len(body["chat_models"]) >= 4, body.get("chat_models"))

        resp = await client.post("/webhook/wrong-secret", json={"message": msg(text="hi")})
        check("wrong secret -> 403", resp.status == 403, resp.status)

        resp = await client.post("/webhook/s3cret", json={"message": msg(text="شو الأخبار؟")})
        check("right secret -> 200", resp.status == 200, resp.status)
        await asyncio.sleep(0.2)
        sent = app["session"].sent_texts()
        check("update processed in background", len(sent) == 1 and "سمعتك" in sent[0], sent)

        resp = await client.post("/webhook/s3cret", data=b"not json", headers={"Content-Type": "application/json"})
        check("bad json -> 400", resp.status == 400, resp.status)

        resp = await client.post("/webhook/s3cret", json={})
        check("empty update -> 200", resp.status == 200, resp.status)

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
