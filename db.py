import asyncpg
from datetime import datetime, timezone

pool: asyncpg.Pool | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (user_id BIGINT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS channels (
  chat_id BIGINT PRIMARY KEY, title TEXT NOT NULL, username TEXT, added_by BIGINT NOT NULL,
  active BOOLEAN NOT NULL DEFAULT TRUE, created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS campaigns (
  id BIGSERIAL PRIMARY KEY, title TEXT NOT NULL, source_chat_id BIGINT NOT NULL,
  source_message_id BIGINT NOT NULL, created_by BIGINT NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft' CHECK(status IN ('draft','active','paused','completed')),
  repeats_per_hour INTEGER NOT NULL DEFAULT 1 CHECK(repeats_per_hour BETWEEN 1 AND 12),
  duration_days INTEGER NOT NULL DEFAULT 1 CHECK(duration_days BETWEEN 1 AND 365),
  interval_seconds INTEGER NOT NULL DEFAULT 3600,
  next_run_at TIMESTAMPTZ, ends_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(), last_run_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS campaign_channels (
  campaign_id BIGINT REFERENCES campaigns(id) ON DELETE CASCADE,
  chat_id BIGINT REFERENCES channels(chat_id) ON DELETE CASCADE,
  PRIMARY KEY(campaign_id, chat_id)
);
CREATE TABLE IF NOT EXISTS deliveries (
  id BIGSERIAL PRIMARY KEY, campaign_id BIGINT NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
  chat_id BIGINT NOT NULL, scheduled_at TIMESTAMPTZ NOT NULL, sent_at TIMESTAMPTZ,
  status TEXT NOT NULL CHECK(status IN ('sent','failed')), error TEXT,
  UNIQUE(campaign_id, chat_id, scheduled_at)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS campaigns_due_idx ON campaigns(status, next_run_at);
"""

async def init(dsn: str):
    global pool
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10, command_timeout=30)
    async with pool.acquire() as c:
        await c.execute(SCHEMA)

async def is_admin(user_id: int) -> bool:
    async with pool.acquire() as c:
        return await c.fetchval('SELECT EXISTS(SELECT 1 FROM admins WHERE user_id=$1)', user_id)

async def claim_first_admin(user_id: int) -> bool:
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute('SELECT pg_advisory_xact_lock(73519204)')
            n = await c.fetchval('SELECT count(*) FROM admins')
            if n == 0:
                await c.execute('INSERT INTO admins(user_id) VALUES($1) ON CONFLICT DO NOTHING', user_id)
                return await c.fetchval('SELECT EXISTS(SELECT 1 FROM admins WHERE user_id=$1)', user_id)
    return False

async def add_env_admins(ids: list[int]):
    if ids:
        async with pool.acquire() as c:
            await c.executemany('INSERT INTO admins(user_id) VALUES($1) ON CONFLICT DO NOTHING', [(x,) for x in ids])
