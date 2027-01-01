"""The model layer: a chain of free-tier providers, each with its own daily counter.

Order matters. The chain starts with the best model available for free and drops
to higher-volume, lower-quality models as each one runs out. One model hitting
its cap never stops the others, because every model is counted separately.

Providers are skipped when their key is missing, so the bot runs on Gemini alone
and gains Groq and Cloudflare the moment those keys are added.
"""

from __future__ import annotations

import asyncio
import base64
import time
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

import aiohttp

import prompts

log = logging.getLogger("providers")


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


# --- keys ------------------------------------------------------------------

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
CF_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
CF_API_TOKEN = os.getenv("CLOUDFLARE_API_TOKEN", "").strip()

GEMINI_API = os.getenv("GEMINI_API_BASE", "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
GROQ_API = "https://api.groq.com/openai/v1"
CF_API = "https://api.cloudflare.com/client/v4"
# OVHcloud AI Endpoints: anonymous, keyless, OpenAI-compatible, 2 req/min per IP per model.
OVH_API = os.getenv("OVH_API_BASE", "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1").rstrip("/")
OVH_ENABLED = os.getenv("OVH_ENABLED", "on").strip().lower() not in {"off", "0", "false", "no"}

TIMEOUT = _int("PROVIDER_TIMEOUT", 30)
MAX_TOKENS = _int("MAX_OUTPUT_TOKENS", 250)
THINKING_LEVEL = os.getenv("THINKING_LEVEL", "minimal").strip()

# --- chain -----------------------------------------------------------------
# Format: provider:model:daily_cap, comma separated. Caps sit under the provider's
# real free limit so the bot degrades before the provider starts refusing.

DEFAULT_LLM_CHAIN = (
    "groq:openai/gpt-oss-120b:90,"               # primary: LPU, sub-second, ~100/day real
    "groq:openai/gpt-oss-20b:90,"                # second Groq model, its own quota
    "gemini:gemini-3.5-flash-lite:480,"          # silent fallback, ~500/day real, ~1.0s
    "gemini:gemini-3.1-flash-lite:480,"          # same class, separate quota
    "ovh:Meta-Llama-3_3-70B-Instruct:600,"       # keyless, 2 req/min per IP, ~1-2s when free
    "gemini:gemma-4-26b-a4b-it:4000,"            # volume model, 14,400/day real, ~11-16s
    "gemini:gemma-4-31b-it:4000,"                # second volume model, often 503/hangs
    "cloudflare:@cf/meta/llama-3.3-70b-instruct-fp8-fast:120,"   # neuron-hungry
    "cloudflare:@cf/meta/llama-3.1-8b-instruct-fp8-fast:300,"    # cheap last resort
)

DEFAULT_STT_CHAIN = (
    "gemini:gemini-transcribe-1:280,"            # ~300/day real, takes OGG/Opus
    "gemini:gemini-3.5-transcribe:280,"          # second Gemini STT model, own quota
    "groq:whisper-large-v3-turbo:90,"            # 100/day real
    "groq:whisper-large-v3:90,"                  # separate model, own quota
)

DAILY_LLM_LIMIT = _int("DAILY_LLM_LIMIT", 5000)      # whole-system ceiling
DAILY_STT_LIMIT = _int("DAILY_STT_LIMIT", 700)
DAILY_TTS_LIMIT = _int("DAILY_TTS_LIMIT", 5000)
DAILY_PER_USER_LIMIT = _int("DAILY_PER_USER_LIMIT", 150)
DAY_UTC_OFFSET_HOURS = _int("DAY_UTC_OFFSET_HOURS", -8)


def _parse_chain(raw: str) -> list[dict]:
    entries = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        parts = chunk.split(":")
        if len(parts) < 3:
            log.warning("ignoring malformed chain entry %r", chunk)
            continue
        provider, model, cap = parts[0].strip(), ":".join(parts[1:-1]).strip(), parts[-1].strip()
        try:
            limit = int(cap)
        except ValueError:
            log.warning("bad cap in chain entry %r", chunk)
            continue
        entries.append({"provider": provider, "model": model, "limit": limit})
    return entries


LLM_CHAIN = _parse_chain(os.getenv("LLM_CHAIN", DEFAULT_LLM_CHAIN))
STT_CHAIN = _parse_chain(os.getenv("STT_CHAIN", DEFAULT_STT_CHAIN))


def _provider_ready(name: str) -> bool:
    if name == "gemini":
        return bool(GEMINI_API_KEY)
    if name == "groq":
        return bool(GROQ_API_KEY)
    if name == "cloudflare":
        return bool(CF_ACCOUNT_ID and CF_API_TOKEN)
    if name == "ovh":
        return OVH_ENABLED  # keyless by design
    return False


def active_chain(chain: list[dict]) -> list[dict]:
    return [e for e in chain if _provider_ready(e["provider"])]


# --- counters --------------------------------------------------------------


class DailyCounter:
    """Counts per key, resetting when the day rolls over in the chosen timezone."""

    def __init__(self, offset_hours: int) -> None:
        self.tz = timezone(timedelta(hours=offset_hours))
        self._day = self.today()
        self._counts: dict[str, int] = defaultdict(int)

    def today(self) -> date:
        return datetime.now(self.tz).date()

    def _roll(self) -> None:
        today = self.today()
        if today != self._day:
            log.info("day rolled over: %s -> %s, counters reset", self._day, today)
            self._day = today
            self._counts.clear()

    def get(self, key: str) -> int:
        self._roll()
        return self._counts[key]

    def add(self, key: str, n: int = 1) -> int:
        self._roll()
        self._counts[key] += n
        return self._counts[key]

    def snapshot(self) -> dict[str, int]:
        self._roll()
        return dict(self._counts)


COUNTERS = DailyCounter(DAY_UTC_OFFSET_HOURS)


MODEL_COOLDOWN_UNTIL: dict[str, float] = {}
COOLDOWN_SECONDS = _int("MODEL_COOLDOWN_SECONDS", 45)


def _model_key(entry: dict) -> str:
    return f"model:{entry['provider']}:{entry['model']}"


def _model_left(entry: dict) -> bool:
    if COUNTERS.get(_model_key(entry)) >= entry["limit"]:
        return False
    until = MODEL_COOLDOWN_UNTIL.get(_model_key(entry), 0)
    if until and time.time() < until:
        return False  # recently rate limited per minute: skip quietly for a bit
    return True


def llm_budget_left() -> bool:
    if COUNTERS.get("llm") >= DAILY_LLM_LIMIT:
        return False
    return any(_model_left(e) for e in active_chain(LLM_CHAIN))


def stt_budget_left() -> bool:
    if COUNTERS.get("stt") >= DAILY_STT_LIMIT:
        return False
    return any(_model_left(e) for e in active_chain(STT_CHAIN))


def tts_budget_left() -> bool:
    return COUNTERS.get("tts") < DAILY_TTS_LIMIT


def user_budget_left(user_id: int) -> bool:
    return COUNTERS.get(f"user:{user_id}") < DAILY_PER_USER_LIMIT


def spend_user(user_id: int) -> None:
    COUNTERS.add(f"user:{user_id}")


# --- errors ----------------------------------------------------------------


class QuotaExhausted(Exception):
    """This model's daily free allowance is used up."""


class ModelUnavailable(Exception):
    """This model cannot serve us: retired, not on the tier, or a per-minute 429."""


# --- response helpers ------------------------------------------------------


def _gemini_text(payload: dict) -> str:
    chunks: list[str] = []
    for step in payload.get("steps") or []:
        for block in step.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                chunks.append(block["text"])
    if chunks:
        return "".join(chunks).strip()
    if isinstance(payload.get("output_text"), str):
        return payload["output_text"].strip()
    for cand in payload.get("candidates") or []:
        for part in (cand.get("content") or {}).get("parts") or []:
            if part.get("text"):
                chunks.append(part["text"])
    return "".join(chunks).strip()


def _classify_429(body: str) -> Exception:
    low = body.lower()
    if "perminute" in low or "per minute" in low or "rate limit" in low:
        return ModelUnavailable(f"per-minute limit: {body[:200]}")
    return QuotaExhausted(body[:200])


# --- providers -------------------------------------------------------------


async def _gemini_chat(session: aiohttp.ClientSession, model: str, prompt: str) -> str:
    # Gemma models on the Gemini API do not take a separate system instruction,
    # so for those the prompt is prefixed instead. Same behaviour, no 400s.
    if model.startswith("gemma"):
        gen = {"max_output_tokens": MAX_TOKENS}
        if THINKING_LEVEL:
            gen["thinking_level"] = THINKING_LEVEL
        body = {
            "model": model,
            "input": f"{prompts.SYSTEM_PROMPT}\n\n{prompt}",
            "generation_config": gen,
        }
    else:
        gen: dict = {"max_output_tokens": MAX_TOKENS}
        if THINKING_LEVEL:
            gen["thinking_level"] = THINKING_LEVEL
        body = {
            "model": model,
            "input": prompt,
            "system_instruction": prompts.SYSTEM_PROMPT,
            "generation_config": gen,
        }
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    async with session.post(
        f"{GEMINI_API}/interactions", json=body, headers=headers,
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
    ) as resp:
        raw = await resp.text()
        if resp.status == 200:
            return _gemini_text(await resp.json())
        low = raw.lower()
        if resp.status == 429 or "resource_exhausted" in low or "quota" in low:
            raise _classify_429(raw)
        if resp.status in (400, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"gemini {resp.status}: {raw[:200]}")


async def _openai_chat(session: aiohttp.ClientSession, base: str, key: str, model: str, prompt: str) -> str:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": MAX_TOKENS,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with session.post(
        f"{base}/chat/completions", json=body, headers=headers,
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
    ) as resp:
        raw = await resp.text()
        if resp.status == 200:
            data = await resp.json()
            try:
                return (data["choices"][0]["message"]["content"] or "").strip()
            except (KeyError, IndexError):
                return ""
        if resp.status == 429:
            raise _classify_429(raw)
        if resp.status in (400, 401, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"{base} {resp.status}: {raw[:200]}")


async def _cloudflare_chat(session: aiohttp.ClientSession, model: str, prompt: str) -> str:
    body = {
        "messages": [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": MAX_TOKENS,
    }
    headers = {"Authorization": f"Bearer {CF_API_TOKEN}", "Content-Type": "application/json"}
    url = f"{CF_API}/{CF_ACCOUNT_ID}/ai/run/{model}"
    async with session.post(url, json=body, headers=headers, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as resp:
        raw = await resp.text()
        if resp.status == 200:
            data = await resp.json()
            if data.get("success") is False:
                raise ModelUnavailable(str(data.get("errors"))[:200])
            return str((data.get("result") or {}).get("response") or "").strip()
        low = raw.lower()
        if resp.status == 429 or "neurons" in low or "capacity" in low or "quota" in low:
            raise _classify_429(raw)
        if resp.status in (400, 401, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"cloudflare {resp.status}: {raw[:200]}")


async def _ovh_chat(session: aiohttp.ClientSession, model: str, prompt: str) -> str:
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": prompts.SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": MAX_TOKENS,
    }
    headers = {"Content-Type": "application/json"}
    async with session.post(
        f"{OVH_API}/chat/completions", json=body, headers=headers,
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
    ) as resp:
        raw = await resp.text()
        if resp.status == 200:
            data = await resp.json()
            try:
                return (data["choices"][0]["message"]["content"] or "").strip()
            except (KeyError, IndexError):
                return ""
        if resp.status == 429:
            raise _classify_429(raw)
        if resp.status in (400, 401, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"ovh {resp.status}: {raw[:200]}")


async def _gemini_transcribe(session: aiohttp.ClientSession, model: str, audio: bytes, mime: str) -> str:
    body = {
        "model": model,
        "input": [{"type": "audio", "data": base64.b64encode(audio).decode("ascii"), "mime_type": mime}],
    }
    lang = os.getenv("TRANSCRIBE_LANGUAGE", "").strip()
    if lang:
        body["generation_config"] = {"transcription_config": {"language_codes": [lang]}}
    headers = {"x-goog-api-key": GEMINI_API_KEY, "Content-Type": "application/json"}
    async with session.post(
        f"{GEMINI_API}/interactions", json=body, headers=headers,
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
    ) as resp:
        raw = await resp.text()
        if resp.status == 200:
            return _gemini_text(await resp.json())
        low = raw.lower()
        if resp.status == 429 or "resource_exhausted" in low or "quota" in low:
            raise _classify_429(raw)
        if resp.status in (400, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"gemini stt {resp.status}: {raw[:200]}")


async def _groq_transcribe(session: aiohttp.ClientSession, model: str, audio: bytes, mime: str) -> str:
    form = aiohttp.FormData()
    form.add_field("model", model)
    form.add_field("file", audio, filename="note.ogg", content_type=mime or "audio/ogg")
    headers = {"Authorization": f"Bearer {GROQ_API_KEY}"}
    async with session.post(
        f"{GROQ_API}/audio/transcriptions", data=form, headers=headers,
        timeout=aiohttp.ClientTimeout(total=TIMEOUT),
    ) as resp:
        raw = await resp.text()
        if resp.status == 200:
            data = await resp.json()
            return str(data.get("text") or "").strip()
        if resp.status == 429:
            raise _classify_429(raw)
        if resp.status in (400, 401, 403, 404):
            raise ModelUnavailable(f"{resp.status} {raw[:200]}")
        raise RuntimeError(f"groq stt {resp.status}: {raw[:200]}")


# --- public API ------------------------------------------------------------


async def _try_chain(session, chain: list[dict], counter_key: str, call) -> str:
    """Walk the chain: best model first, next one when a model is used up."""
    errors: list[str] = []
    attempted = 0
    quota_failures = 0
    for entry in active_chain(chain):
        if not _model_left(entry):
            continue
        attempted += 1
        COUNTERS.add(_model_key(entry))
        COUNTERS.add(counter_key)
        try:
            text = await call(entry)
        except QuotaExhausted as exc:
            log.warning("%s/%s out of quota: %s", entry["provider"], entry["model"], exc)
            errors.append(f"{entry['model']}: quota")
            quota_failures += 1
            continue
        except ModelUnavailable as exc:
            if "per-minute" in str(exc):
                MODEL_COOLDOWN_UNTIL[_model_key(entry)] = time.time() + COOLDOWN_SECONDS
            log.warning("%s/%s unavailable: %s", entry["provider"], entry["model"], exc)
            errors.append(f"{entry['model']}: unavailable")
            # A per-minute 429 is worth one quick retry on the next model, not a wait.
            continue
        except Exception as exc:  # noqa: BLE001
            log.exception("%s/%s failed: %s", entry["provider"], entry["model"], exc)
            errors.append(f"{entry['model']}: {exc}")
            continue
        if text:
            log.info("answered by %s/%s (%d chars)", entry["provider"], entry["model"], len(text))
            return text
        errors.append(f"{entry['model']}: empty")
    # No model had room left, or every model we tried said it is used up:
    # either way the honest answer to the user is "the daily limit is done".
    if attempted == 0 or quota_failures == attempted:
        raise QuotaExhausted("every model in the chain is used up for today")
    raise RuntimeError("; ".join(errors[-3:]) or "no model answered")


async def chat(session: aiohttp.ClientSession, prompt: str) -> str:
    async def call(entry: dict) -> str:
        provider, model = entry["provider"], entry["model"]
        if provider == "gemini":
            return await _gemini_chat(session, model, prompt)
        if provider == "groq":
            return await _openai_chat(session, GROQ_API, GROQ_API_KEY, model, prompt)
        if provider == "cloudflare":
            return await _cloudflare_chat(session, model, prompt)
        if provider == "ovh":
            return await _ovh_chat(session, model, prompt)
        raise ModelUnavailable(f"unknown provider {provider}")

    return await _try_chain(session, LLM_CHAIN, "llm", call)


async def transcribe(session: aiohttp.ClientSession, audio: bytes, mime: str = "audio/ogg") -> str:
    async def call(entry: dict) -> str:
        provider, model = entry["provider"], entry["model"]
        if provider == "gemini":
            return await _gemini_transcribe(session, model, audio, mime)
        if provider == "groq":
            return await _groq_transcribe(session, model, audio, mime)
        raise ModelUnavailable(f"unknown stt provider {provider}")

    return await _try_chain(session, STT_CHAIN, "stt", call)


def status() -> dict:
    snap = COUNTERS.snapshot()
    models = []
    for entry in active_chain(LLM_CHAIN):
        key = _model_key(entry)
        models.append(
            {
                "model": f"{entry['provider']}/{entry['model']}",
                "used": snap.get(key, 0),
                "limit": entry["limit"],
                "cooling": MODEL_COOLDOWN_UNTIL.get(key, 0) > time.time(),
            }
        )
    stt = []
    for entry in active_chain(STT_CHAIN):
        key = _model_key(entry)
        stt.append(
            {
                "model": f"{entry['provider']}/{entry['model']}",
                "used": snap.get(key, 0),
                "limit": entry["limit"],
            }
        )
    return {
        "day": str(COUNTERS.today()),
        "llm": {"used": snap.get("llm", 0), "limit": DAILY_LLM_LIMIT},
        "stt": {"used": snap.get("stt", 0), "limit": DAILY_STT_LIMIT},
        "tts": {"used": snap.get("tts", 0), "limit": DAILY_TTS_LIMIT},
        "per_user_limit": DAILY_PER_USER_LIMIT,
        "chat_models": models,
        "stt_models": stt,
        "providers_configured": sorted({e["provider"] for e in active_chain(LLM_CHAIN)}),
    }
