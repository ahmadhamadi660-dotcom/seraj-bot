"""Tests for the provider chain: fall-through, per-model counters, provider skipping."""

from __future__ import annotations

import asyncio
import os
import sys

os.environ.setdefault("GEMINI_API_KEY", "TEST-KEY")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import providers  # noqa: E402


class Resp:
    def __init__(self, status, text):
        self.status = status
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text

    async def json(self):
        return self._text


class ChainSession:
    """Answers per model according to the OUTCOME map."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.seen = []

    def post(self, url, json=None, data=None, headers=None, timeout=None, **kw):
        model = (json or {}).get("model") or "?"
        self.seen.append(model)
        kind = self.outcome.get(model, "ok")
        if kind == "quota":
            return Resp(429, "RESOURCE_EXHAUSTED GenerateRequestsPerDayPerProjectPerModel-FreeTier quota")
        if kind == "rpm":
            return Resp(429, "429 Too Many Requests, per minute rate limit reached")
        if kind == "gone":
            return Resp(404, "model not found")
        if url.endswith("/interactions"):
            return Resp(200, {"steps": [{"content": [{"type": "text", "text": f"رد من {model}"}]}]})
        return Resp(200, {"choices": [{"message": {"content": f"رد من {model}"}}], "result": {"response": f"رد من {model}"}})


def reset():
    providers.COUNTERS = providers.DailyCounter(3)


async def main() -> int:
    failures = []

    def check(name, cond, detail=""):
        print(("PASS " if cond else "FAIL ") + name + ("" if cond else f"  <- {detail}"))
        if not cond:
            failures.append(name)

    # 1. best model answers, nothing else is touched
    reset()
    s = ChainSession({})
    text = await providers.chat(s, "مرحبا")
    check("first model answers", text.startswith("رد من gemini-3.5-flash-lite"), text)
    check("only one model called", len(s.seen) == 1, s.seen)
    check("model counter incremented", providers.COUNTERS.get("model:gemini:gemini-3.5-flash-lite") == 1)
    check("global counter incremented", providers.COUNTERS.get("llm") == 1)

    # 2. first model out of quota -> second model answers, counters stay separate
    reset()
    s = ChainSession({"gemini-3.5-flash-lite": "quota"})
    text = await providers.chat(s, "مرحبا")
    check("falls to second model", "gemini-3.1-flash-lite" in text, text)
    check("quota model not counted as answer", providers.COUNTERS.get("model:gemini:gemini-3.1-flash-lite") == 1)
    check("both attempts counted globally", providers.COUNTERS.get("llm") == 2, providers.COUNTERS.snapshot())

    # 3. a model at its own cap is skipped entirely
    reset()
    providers.COUNTERS.add("model:gemini:gemini-3.5-flash-lite", 480)
    s = ChainSession({})
    text = await providers.chat(s, "مرحبا")
    check("capped model skipped", "gemini-3.5-flash-lite" not in s.seen, s.seen)
    check("next model used", "gemini-3.1-flash-lite" in text, text)

    # 4. per-minute 429 and 404 also fall through, without burning the day
    reset()
    s = ChainSession({"gemini-3.5-flash-lite": "rpm", "gemini-3.1-flash-lite": "gone"})
    text = await providers.chat(s, "مرحبا")
    third = providers.active_chain(providers.LLM_CHAIN)[2]["model"]
    check("rpm/404 fall through to the third model", third in text, f"{third} vs {text}")

    # 5. everything out of quota -> QuotaExhausted
    reset()
    s = ChainSession({m["model"]: "quota" for m in providers.active_chain(providers.LLM_CHAIN)})
    try:
        await providers.chat(s, "مرحبا")
        check("all quota -> raises", False, "no exception")
    except providers.QuotaExhausted:
        check("all quota -> QuotaExhausted", True)

    # 6. provider without a key is not in the chain
    reset()
    names = {m["provider"] for m in providers.active_chain(providers.LLM_CHAIN)}
    check("groq skipped without key", "groq" not in names, names)
    check("cloudflare skipped without key", "cloudflare" not in names, names)
    check("gemini present", "gemini" in names, names)

    # 7. adding a groq key brings its models in
    providers.GROQ_API_KEY = "TEST"
    names = {m["provider"] for m in providers.active_chain(providers.LLM_CHAIN)}
    check("groq included with key", "groq" in names, names)
    providers.GROQ_API_KEY = ""

    # 8. global ceiling stops the chain even when models have room
    reset()
    providers.DAILY_LLM_LIMIT = 1
    providers.COUNTERS.add("llm", 1)
    check("global ceiling respected", providers.llm_budget_left() is False)
    providers.DAILY_LLM_LIMIT = 5000

    # 9. STT chain: transcribe falls through Gemini to Groq shape
    reset()
    s = ChainSession({"gemini-transcribe-1": "quota"})
    text = await providers.transcribe(s, b"audio", "audio/ogg")
    check("stt falls through", "gemini-3.5-transcribe" in text, text)

    # 10. Groq first when a key exists, and it answers with its own shape
    reset()
    providers.GROQ_API_KEY = "TEST"
    providers.MODEL_COOLDOWN_UNTIL.clear()
    names = [f"{m['provider']}/{m['model']}" for m in providers.active_chain(providers.LLM_CHAIN)]
    check("groq is first in the chain", names[0] == "groq/openai/gpt-oss-120b", names[:3])
    s = ChainSession({})
    text = await providers.chat(s, "مرحبا")
    check("groq answers first", "gpt-oss-120b" in text, text)
    check("gemini untouched", providers.COUNTERS.get("model:gemini:gemini-3.5-flash-lite") == 0)

    # 11. Groq out of daily quota -> silent fallback to Gemini, same reply shape
    reset()
    s = ChainSession({"openai/gpt-oss-120b": "quota", "openai/gpt-oss-20b": "quota"})
    text = await providers.chat(s, "مرحبا")
    check("quota on groq -> gemini answers silently", "gemini-3.5-flash-lite" in text, text)
    check("no exception to the caller", isinstance(text, str) and bool(text))

    # 12. per-minute 429 puts that model on cooldown, next request skips it
    reset()
    s = ChainSession({"openai/gpt-oss-120b": "rpm"})
    await providers.chat(s, "مرحبا")
    check("rpm -> cooldown set", providers.MODEL_COOLDOWN_UNTIL.get("model:groq:openai/gpt-oss-120b", 0) > 0)
    s2 = ChainSession({})
    await providers.chat(s2, "مرحبا")
    check("cooldown -> model skipped next time", "openai/gpt-oss-120b" not in s2.seen, s2.seen)
    providers.MODEL_COOLDOWN_UNTIL.clear()
    providers.GROQ_API_KEY = ""

    # 13. OVH is keyless: it is in the chain with no configuration at all
    reset()
    names = {m["provider"] for m in providers.active_chain(providers.LLM_CHAIN)}
    check("ovh active without a key", "ovh" in names, names)
    # 14. an empty reply from a model falls through to the next one
    reset()
    class EmptyThenGood(ChainSession):
        def post(self, url, json=None, data=None, headers=None, timeout=None, **kw):
            model = (json or {}).get("model") or "?"
            if model == "Meta-Llama-3_3-70B-Instruct":
                self.seen.append(model)
                return Resp(200, {"choices": [{"message": {"content": ""}}]})
            return super().post(url, json=json, data=data, headers=headers, timeout=timeout, **kw)
    s = EmptyThenGood({"gemini-3.5-flash-lite": "quota", "gemini-3.1-flash-lite": "quota"})
    text = await providers.chat(s, "مرحبا")
    check("empty reply falls through", bool(text) and "gemma" in text, text)

    # 15. status reports every model with its own numbers
    st = providers.status()
    # four Gemini models are active with no Groq or Cloudflare keys present
    check("status lists models", len(st["chat_models"]) >= 4, st["chat_models"])
    check("status has limits", st["llm"]["limit"] == 5000, st["llm"])

    print()
    if failures:
        print(f"{len(failures)} FAILED: {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
