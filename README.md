# مساعد تيليغرام — Telegram assistant on free tiers

بوت تيليغرام: تكتب له فيرد كتابة، وتبعت له رسالة صوتية فيرد بصوت. كل شي على الطبقات المجانية:
Gemini للردود والنسخ الصوتي، edge-tts للأصوات السورية، وRender للاستضافة.

A Telegram bot that takes text and voice notes and answers in kind. Python, one process,
webhook mode, no database. Everything runs on free tiers; nothing needs a card.

---

## 1. What you need (both free, no card)

| Thing | Where | Note |
| --- | --- | --- |
| Bot token | [@BotFather](https://t.me/BotFather) → `/newbot` | free, instant |
| Gemini API key | <https://aistudio.google.com/apikey> | free tier, no card. Google may ask for a phone check on extra projects |

Python 3.11 or newer.

## 2. Run it locally (optional, to test before deploying)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then fill in the three values
set -a; source .env; set +a
python bot.py                 # listens on http://localhost:8080/health
python tests/smoke_test.py    # offline checks, no keys needed

# with your real keys in .env, this proves the whole chain end to end:
# Telegram token -> Gemini text -> edge-tts Arabic audio -> Gemini transcription
python scripts/doctor.py
```

Locally you still need a public HTTPS URL for the webhook, so most people skip straight to Render.

## 3. Deploy on Render (free instance)

1. Push this folder to a GitHub repo (private is fine).
2. Render → **New → Web Service** → connect the repo.
3. Settings:
   - Language: **Python**
   - Build command: `pip install -r requirements.txt`
   - Start command: `python bot.py`
   - Instance type: **Free**
   - Health check path: `/health`
4. Add environment variables (Render → Environment):

   | Key | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | from BotFather |
   | `GEMINI_API_KEY` | from AI Studio |
   | `REQUIRED_CHANNEL` | optional: `@channel` to gate the bot |
   | `WEBHOOK_SECRET` | any long random string: `python -c "import secrets;print(secrets.token_urlsafe(32))"` |
   | `PYTHON_VERSION` | `3.11.9` |

   (`render.yaml` in this repo already declares these if you deploy as a Blueprint.)
5. Deploy, wait for **Live**, then open `https://<your-app>.onrender.com/health`.
   You should see `{"ok": true, "used": {...}}`.
6. Before registering the webhook, run the doctor against the live deployment's keys:

   ```bash
   set -a; source .env; set +a
   python scripts/doctor.py
   ```

   It checks the bot token, a Gemini reply, edge-tts Arabic audio, and transcribes that
   audio back through Gemini. If it prints all OK, the voice path works and any problem
   left is only in the webhook.

## 4. Register the webhook (one step, after deploy)

```bash
TELEGRAM_BOT_TOKEN=... WEBHOOK_SECRET=... PUBLIC_BASE_URL=https://<your-app>.onrender.com \
    python scripts/set_webhook.py
```

It prints `getMe`, `setWebhook` and the resulting `getWebhookInfo`. Then open the bot in
Telegram, press Start, send a text message and a voice note.

Equivalent curl, if you prefer:

```bash
curl "https://api.telegram.org/bot$TELEGRAM_BOT_TOKEN/setWebhook" \
  -d "url=https://<your-app>.onrender.com/webhook/$WEBHOOK_SECRET" \
  -d "secret_token=$WEBHOOK_SECRET" \
  -d 'allowed_updates=["message"]'
```

Useful while debugging:

```bash
python scripts/set_webhook.py --info      # what Telegram currently has
python scripts/set_webhook.py --delete    # unregister
```

## 5. Keep it warm (important on Render free)

A free Render web service sleeps after 15 minutes with no traffic and takes about a
minute to wake, so the first message after a quiet spell is slow. Two options:

- Accept the one-minute wait.
- Add a free cron ping (for example <https://cron-job.org>) to `https://<your-app>.onrender.com/health`
  every 10 minutes. Keep it to waking hours only (say 08:00–24:00 Beirut) so the service stays
  under the 750 free instance-hours per month.

## 6. Channel subscription gate (optional, on when a channel is set)

If `REQUIRED_CHANNEL` is set, nobody can use the bot until they subscribe to that channel.

- `REQUIRED_CHANNEL=@yourchannel` or `REQUIRED_CHANNEL=-1001234567890`
- `CHANNEL_GATE=off` switches the whole gate off without clearing the channel
- `CHANNEL_INVITE_LINK=...` for a private channel that has no public username
- `CHANNEL_VERIFY_TTL=300` seconds a passing check is remembered before re-checking

**The bot must be an admin in that channel.** Without admin rights Telegram refuses
`getChatMember` and the gate cannot see who is subscribed. Add the bot to the channel,
then Channel settings, Administrators, Add Administrator, pick the bot, save.

What a blocked user sees: one message naming the channel, a button that opens the channel,
and a button «تحقق من الاشتراك». Pressing it re-checks membership with `getChatMember`,
welcomes them in if they subscribed, or shows an alert saying they still are not.

If Telegram cannot answer the check at all (wrong channel id, bot not admin, channel
deleted) the gate lets people through rather than locking everyone out, and the reason
appears on `/health` under `channel_gate.last_error`.

## 7. Where to change things

| What | File |
| --- | --- |
| The assistant's personality, dialect, tone | `prompts.py` → `SYSTEM_PROMPT` |
| All the user-facing short messages (limit reached, errors) | `prompts.py` |
| Models, voices, daily caps | environment variables (see `.env.example`) |

## 8. What it can do per day, and what happens when it can't

`providers.py` holds a chain of models. The best free model answers first; when its
own daily allowance is used up the next one takes over. Every model has its own
counter, so one running out never stops the others. A provider with no key is simply
skipped, so the bot runs on Gemini alone and gains Groq and Cloudflare the moment
those keys are added.

| Model | Daily cap here | Real free limit | Quality |
| --- | --- | --- | --- |
| Gemini 3.5 Flash-Lite | 480 | ~500/day | best free tier, good Levantine Arabic |
| Gemini 3.1 Flash-Lite | 480 | ~500/day | same class, separate quota |
| Groq gpt-oss-120b | 90 | ~100/day | fast, decent Arabic |
| Gemma 4 26B-A4B | 4000 | 14,400/day, 30/min | volume model, ~11-16s per reply |
| Gemma 4 31B | 4000 | 14,400/day, 30/min | volume model, was 503 / hanging on 31 Dec |
| Groq gpt-oss-20b | 90 | ~100/day | small and fast |
| Cloudflare Llama 3.3 70B | 120 | 10,000 neurons/day | decent, neuron-hungry |
| Cloudflare Llama 3.1 8B | 300 | shared 10k neurons | last resort, weak Arabic |

Whole-system ceilings: **5,000 replies**, **700 voice notes**, **5,000 spoken replies**,
**150 messages per person**, all configurable.

What that means honestly:

- The first ~960 replies of the day come from Flash-Lite, the good tier.
- Beyond that, about 4 out of 5 replies come from Gemma. It answers, but it is a small
  open model: expect more MSA instead of Lebanese, longer answers, and occasional
  formatting the prompt asked it not to use.
- 5,000 a day spread over a normal day is about 5 messages a minute, which is fine.
  A burst of 20 people at once hits the 15/min and 30/min per-model limits, and those
  requests cascade down the chain to the weaker models rather than failing.
- Voice is the real wall: transcription is capped near 400-700 a day (Gemini 300 +
  Groq 200 + a second Gemini model), so voice traffic cannot reach 5,000 regardless of
  how many text models are stacked.
- If you add no Groq and no Cloudflare keys, the ceiling is about 5,000 text replies
  and ~600 voice notes on Gemini alone.

Budgets reset at midnight US Pacific (about 10:00 in Beirut), the same moment Google's
free quota resets. Change `DAY_UTC_OFFSET_HOURS` to `3` to reset at local midnight.

When a ceiling is reached, the user gets one short Arabic message and nothing more that
day. `/usage` shows today's counts per model.

## 9. Known weak points (read this)

- **edge-tts is unofficial.** It drives Microsoft Edge's read-aloud service. It has real
  Syrian voices and costs nothing, but Microsoft has not licensed it for automated use and
  it broke for everyone in October 2026 when tokens changed. If it fails, the bot falls back
  to a second voice, then to a text reply. Keep the text reply path working.
- **Gemini's free tier is not private.** Google uses free-tier prompts and responses to
  improve its products, and human reviewers may read them. Do not send anything sensitive.
  The system prompt asks the assistant to say this once if asked.
- **No database.** Conversation memory is in RAM: it disappears on restart and is not shared
  between instances. That is deliberate, it keeps the whole thing free.
- **One key, one shared quota.** Every user draws from the same free limits. This is a
  personal/small-group assistant, not a public service.
- **The Gemini request shape is new.** This talks to the Interactions API
  (`POST /v1beta/interactions`), which is what Google's current docs use. If Google moves
  it, `scripts/doctor.py` will say so in one line before you touch anything else.
- **Free tiers change.** If a model id stops working, edit `LLM_CHAIN`; the bot already
  falls through the chain when a model is out of quota, retired, or rate-limited.
- **Volume models are a downgrade.** At a few thousand messages a day most replies come
  from Gemma, which is visibly weaker at Lebanese Arabic than Flash-Lite. If quality
  matters more than volume, lower `DAILY_LLM_LIMIT` to about 900 and the bot will stop
  at the end of the good tier instead of switching down.

## 10. Files

```
bot.py                 webhook server, Telegram, edge-tts, memory, quota messages
providers.py           the model chain (Gemini, Groq, Cloudflare), per-model daily counters
prompts.py             system prompt and all user-facing short messages
requirements.txt       aiohttp, edge-tts
render.yaml            Render blueprint (optional)
.env.example           every environment variable with its default
scripts/set_webhook.py register / inspect / delete the Telegram webhook
scripts/doctor.py      first-run check with real keys: token, Gemini, edge-tts, transcription
tests/smoke_test.py    offline: routing, memory, quotas, text/voice symmetry
tests/chain_test.py    offline: model fall-through, per-model counters, provider skipping
tests/gate_test.py     offline: subscription gate, the check button, cache, fail-open
tests/webhook_test.py  offline: HTTP layer, secret check, health endpoint
```
