"""Run inside the bot container with an interactive terminal:
docker compose exec -it bot python -m app.mtproto_login
"""
import asyncio
import os
from pathlib import Path
from telethon import TelegramClient


async def main():
    api_id = os.getenv("TG_API_ID", "").strip()
    api_hash = os.getenv("TG_API_HASH", "").strip()
    if not api_id or not api_hash:
        raise SystemExit("Сначала задайте TG_API_ID и TG_API_HASH в .env и пересоздайте контейнер.")
    session_dir = Path(os.getenv("TG_SESSION_DIR", "/app/data"))
    session_dir.mkdir(parents=True, exist_ok=True)
    client = TelegramClient(str(session_dir / "utronix_user"), int(api_id), api_hash)
    await client.start()
    me = await client.get_me()
    print(f"MTProto-сессия сохранена. Аккаунт: @{me.username or 'без username'} (ID {me.id})")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
