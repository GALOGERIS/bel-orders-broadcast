"""Optional MTProto username resolver.

The logged-in Telegram user account is used only to resolve public usernames.
Actual group bans are always executed by the bot through Bot API.
"""
import asyncio
import logging
import os
from pathlib import Path

from telethon import TelegramClient
from telethon.errors import UsernameInvalidError, UsernameNotOccupiedError

log = logging.getLogger("utronix-mtproto")
_client = None
_lock = asyncio.Lock()


def _credentials():
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    if not api_id or not api_hash:
        return None
    try:
        return int(api_id), api_hash
    except ValueError:
        log.error("TG_API_ID must be an integer")
        return None


async def get_client():
    global _client
    if _client and _client.is_connected():
        return _client
    async with _lock:
        if _client and _client.is_connected():
            return _client
        credentials = _credentials()
        if not credentials:
            return None
        session_dir = Path(os.getenv("TG_SESSION_DIR", "/app/data"))
        session_dir.mkdir(parents=True, exist_ok=True)
        client = TelegramClient(str(session_dir / "utronix_user"), *credentials)
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            log.warning("MTProto session is not authorized; run python -m app.mtproto_login")
            return None
        _client = client
        log.info("MTProto username resolver connected")
        return _client


async def resolve_username(username: str):
    client = await get_client()
    if not client:
        return None
    try:
        entity = await client.get_entity(username.lstrip("@"))
        if not getattr(entity, "id", None) or getattr(entity, "bot", False):
            return None
        return {"id": int(entity.id), "username": getattr(entity, "username", None)}
    except (UsernameInvalidError, UsernameNotOccupiedError):
        return None


async def close():
    global _client
    if _client:
        await _client.disconnect()
        _client = None
