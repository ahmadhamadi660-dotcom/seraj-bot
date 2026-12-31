#!/usr/bin/env python3
"""Register (or inspect) the Telegram webhook for the deployed bot.

Usage:
    TELEGRAM_BOT_TOKEN=... WEBHOOK_SECRET=... PUBLIC_BASE_URL=https://app.onrender.com \
        python scripts/set_webhook.py

    python scripts/set_webhook.py --info     # show the current webhook
    python scripts/set_webhook.py --delete   # remove it (back to long polling)
"""

from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
BASE = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")


def call(method: str, **params):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    data = urllib.parse.urlencode(params).encode() if params else None
    with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=30) as resp:
        return json.loads(resp.read().decode())


def main() -> int:
    if not TOKEN:
        print("TELEGRAM_BOT_TOKEN is not set")
        return 1

    if "--info" in sys.argv:
        print(json.dumps(call("getWebhookInfo"), indent=2, ensure_ascii=False))
        return 0

    if "--delete" in sys.argv:
        print(json.dumps(call("deleteWebhook"), indent=2))
        return 0

    if not BASE or not SECRET:
        print("PUBLIC_BASE_URL and WEBHOOK_SECRET must be set")
        return 1

    me = call("getMe")
    if not me.get("ok"):
        print("getMe failed:", me)
        return 1
    print("bot:", me["result"].get("username"))

    url = f"{BASE}/webhook/{SECRET}"
    result = call(
        "setWebhook",
        url=url,
        secret_token=SECRET,
        allowed_updates=json.dumps(["message", "callback_query"]),
        drop_pending_updates="true",
        max_connections="40",
    )
    print("setWebhook:", json.dumps(result, indent=2))
    print("webhook url:", url)
    print(json.dumps(call("getWebhookInfo"), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
