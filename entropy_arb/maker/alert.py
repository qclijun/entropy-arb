"""Telegram alert sender and read-only chat discovery (spec 6.3). Secrets come from .env."""
from __future__ import annotations

import os
import urllib.parse
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

import aiohttp


def _redact_token(text: str, token: str) -> str:
    if not token:
        return text
    out = text.replace(token, "<redacted>")
    quoted = urllib.parse.quote(token, safe="")
    if quoted and quoted != token:
        out = out.replace(quoted, "<redacted>")
    return out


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


async def discover_telegram_chats(
    session: Any,
    token: Optional[str] = None,
    *,
    base_url: str = "https://api.telegram.org",
) -> Dict[str, Any]:
    """Query `getMe` and short-timeout `getUpdates` without exposing the bot token."""
    tok = (token if token is not None else os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not tok:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is unset")

    async def _tg_get(endpoint: str, params: Optional[Mapping[str, Any]] = None) -> Mapping[str, Any]:
        url = f"{base_url.rstrip('/')}/bot{tok}/{endpoint}"
        try:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                status = int(getattr(resp, "status", 200))
                payload = await resp.json(content_type=None)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"telegram {endpoint} failed: {_redact_token(str(exc), tok)}") from None
        if status >= 400 or not isinstance(payload, Mapping) or payload.get("ok") is not True:
            desc = payload.get("description") if isinstance(payload, Mapping) else f"HTTP {status}"
            raise RuntimeError(f"telegram {endpoint} error: {_redact_token(str(desc), tok)}")
        return payload

    me_resp = await _tg_get("getMe")
    upd_resp = await _tg_get("getUpdates", params={"limit": 50})
    me = me_resp.get("result") or {}
    updates = upd_resp.get("result") or []

    seen: set[str] = set()
    chats: List[Dict[str, str]] = []
    for upd in updates:
        if not isinstance(upd, Mapping):
            continue
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            entry = upd.get(key)
            chat = entry.get("chat") if isinstance(entry, Mapping) else None
            if not isinstance(chat, Mapping) or chat.get("id") is None:
                continue
            cid = str(chat["id"])
            if cid in seen:
                continue
            seen.add(cid)
            label = str(chat.get("title") or chat.get("username") or chat.get("first_name") or "")
            chats.append({"chat_id": cid, "type": str(chat.get("type") or ""), "label": label})

    return {
        "bot_id": me.get("id"),
        "bot_username": str(me.get("username") or ""),
        "configured_chat_id": (os.getenv("TELEGRAM_CHAT_ID") or "").strip() or None,
        "update_count": len(updates),
        "chats": chats,
    }


def render_telegram_discovery(info: Mapping[str, Any]) -> str:
    """Format bot identity and discovered Telegram chat IDs for human setup."""
    username = str(info.get("bot_username") or "")
    bot_tag = f"@{username}" if username else "(unknown bot)"
    configured = info.get("configured_chat_id") or "unset"
    chats = info.get("chats") or []
    lines = [
        f"telegram bot {bot_tag} (id={info.get('bot_id')}) "
        f"configured_chat_id={configured} updates={info.get('update_count', 0)}"
    ]
    if chats:
        for ch in chats:
            lines.append(f"  chat_id={ch['chat_id']} type={ch.get('type') or '-'} label={ch.get('label') or '-'}")
        lines.append(f"Set in .env: TELEGRAM_CHAT_ID={chats[0]['chat_id']}")
    else:
        lines.append(
            f"No chats seen yet. Open Telegram, send /start (or any message) to {bot_tag}, "
            "then re-run: .venv/bin/python -m entropy_arb.maker.spy_runner --find-telegram-chat"
        )
    return "\n".join(lines)
