"""Telegram Bot API sender (httpx, no python-telegram-bot dependency)."""
import logging
import os

import httpx

log = logging.getLogger(__name__)

_SEND_URL = "https://api.telegram.org/bot{token}/sendMessage"


def send_message(text: str) -> bool | None:
    """
    Send text to TELEGRAM_CHAT_ID via the configured bot.

    Returns True when sent, False on an HTTP failure (worth retrying next cycle),
    and None when Telegram is not configured (the alert still goes to the feed).
    """
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")
    if not token or not chat_id:
        log.warning("Telegram not configured — set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID")
        return None

    url = _SEND_URL.format(token=token)
    try:
        with httpx.Client(timeout=15) as client:
            resp = client.post(url, json={"chat_id": chat_id, "text": text})
            resp.raise_for_status()
        log.info("Telegram message sent (%d chars)", len(text))
        return True
    except httpx.HTTPError as exc:
        log.warning("Telegram sendMessage failed: %s", exc)
        return False
