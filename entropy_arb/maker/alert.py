"""Telegram alert sender for L2 / L3 / HALT (spec 6.3). Secrets come from .env."""
from __future__ import annotations

import os
from typing import Awaitable, Callable, Optional

import aiohttp


def telegram_from_env(session: aiohttp.ClientSession) -> Optional[Callable[[str], Awaitable[None]]]:
    """Sender built from TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, or None if unset."""
    token, chat = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return None
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    async def send(text: str) -> None:
        async with session.post(url, json={"chat_id": chat, "text": text},
                                timeout=aiohttp.ClientTimeout(total=10)) as r:
            r.raise_for_status()

    return send
