import asyncpg
from datetime import datetime, timezone

pool: asyncpg.Pool | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS admins (user_id BIGINT PRIMARY KEY, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS admin_roles (
 user_id BIGINT PRIMARY KEY,
 rank TEXT NOT NULL CHECK(rank IN ('owner','deputy','senior','admin','moderator')),
 added_by BIGINT,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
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
CREATE TABLE IF NOT EXISTS users (user_id BIGINT PRIMARY KEY, username TEXT, first_name TEXT, access_granted BOOLEAN NOT NULL DEFAULT FALSE, granted_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS payment_invoices (id BIGSERIAL PRIMARY KEY, user_id BIGINT NOT NULL REFERENCES users(user_id), invoice_code TEXT NOT NULL UNIQUE, amount_nano BIGINT NOT NULL, status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','paid','expired')), tx_hash TEXT UNIQUE, tx_lt TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT now(), paid_at TIMESTAMPTZ);
CREATE INDEX IF NOT EXISTS payment_invoice_pending_idx ON payment_invoices(status, created_at);
CREATE INDEX IF NOT EXISTS campaigns_due_idx ON campaigns(status, next_run_at);
CREATE TABLE IF NOT EXISTS campaign_templates (
  id BIGSERIAL PRIMARY KEY,
  owner_user_id BIGINT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
  title TEXT NOT NULL,
  source_chat_id BIGINT NOT NULL,
  source_message_id BIGINT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS campaign_templates_owner_idx ON campaign_templates(owner_user_id, id DESC);
CREATE TABLE IF NOT EXISTS audit_log (
  id BIGSERIAL PRIMARY KEY,
  actor_user_id BIGINT,
  action TEXT NOT NULL,
  entity_type TEXT,
  entity_id TEXT,
  details JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS audit_log_created_idx ON audit_log(created_at DESC);
CREATE INDEX IF NOT EXISTS deliveries_failed_idx ON deliveries(status, scheduled_at DESC);
CREATE TABLE IF NOT EXISTS scam_reports (
  id BIGSERIAL PRIMARY KEY, reporter_id BIGINT NOT NULL,
  target_username TEXT, target_id BIGINT, evidence TEXT NOT NULL,
  evidence_type TEXT NOT NULL CHECK(evidence_type IN ('photo','document','link')),
  category TEXT NOT NULL DEFAULT 'Другое',
  status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
  reviewed_by BIGINT, reviewed_at TIMESTAMPTZ, created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK(target_username IS NOT NULL OR target_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS scam_reports_pending_idx ON scam_reports(status,created_at DESC);
CREATE TABLE IF NOT EXISTS scam_records (
  id BIGSERIAL PRIMARY KEY, target_username TEXT, target_id BIGINT,
  category TEXT NOT NULL, source_report_id BIGINT NOT NULL UNIQUE REFERENCES scam_reports(id),
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  CHECK(target_username IS NOT NULL OR target_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS scam_records_username_idx ON scam_records(lower(target_username));
CREATE INDEX IF NOT EXISTS scam_records_id_idx ON scam_records(target_id);
CREATE TABLE IF NOT EXISTS chat_seen_members (
  chat_id BIGINT NOT NULL,
  user_id BIGINT NOT NULL,
  username TEXT,
  first_name TEXT,
  first_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY(chat_id,user_id)
);
CREATE INDEX IF NOT EXISTS chat_seen_members_username_idx ON chat_seen_members(chat_id,lower(username));
CREATE TABLE IF NOT EXISTS chat_clone_alerts (
  chat_id BIGINT NOT NULL,
  new_user_id BIGINT NOT NULL,
  similar_user_id BIGINT NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY(chat_id,new_user_id,similar_user_id)
);

CREATE TABLE IF NOT EXISTS moderation_chats (
 chat_id BIGINT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', chat_type TEXT NOT NULL DEFAULT 'supergroup',
 active BOOLEAN NOT NULL DEFAULT TRUE, added_at TIMESTAMPTZ NOT NULL DEFAULT now(), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS group_moderation_settings (
 chat_id BIGINT PRIMARY KEY REFERENCES moderation_chats(chat_id) ON DELETE CASCADE,
 enabled BOOLEAN NOT NULL DEFAULT FALSE, anti_links BOOLEAN NOT NULL DEFAULT TRUE,
 anti_flood BOOLEAN NOT NULL DEFAULT TRUE, captcha BOOLEAN NOT NULL DEFAULT FALSE,
 warn_limit INTEGER NOT NULL DEFAULT 3 CHECK(warn_limit BETWEEN 2 AND 10), updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS moderation_warnings (
 id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 moderator_id BIGINT NOT NULL, reason TEXT NOT NULL DEFAULT '', active BOOLEAN NOT NULL DEFAULT TRUE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS moderation_warnings_active_idx ON moderation_warnings(chat_id,user_id,active);
CREATE TABLE IF NOT EXISTS moderation_message_events (
 id BIGSERIAL PRIMARY KEY, chat_id BIGINT NOT NULL, user_id BIGINT NOT NULL,
 message_text TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS moderation_message_events_recent_idx ON moderation_message_events(chat_id,user_id,created_at DESC);
CREATE TABLE IF NOT EXISTS global_bans (
 user_id BIGINT PRIMARY KEY, username TEXT, reason TEXT NOT NULL, banned_by BIGINT NOT NULL,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(), revoked_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS global_ban_results (
 user_id BIGINT NOT NULL REFERENCES global_bans(user_id) ON DELETE CASCADE,
 chat_id BIGINT NOT NULL, status TEXT NOT NULL, error TEXT, updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 PRIMARY KEY(user_id,chat_id)
);

"""

async def init(dsn: str):
    global pool
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=10, command_timeout=30)
    async with pool.acquire() as c:
        await c.execute(SCHEMA)
        # Existing root admins retain full ownership after the role system migration.
        await c.execute("""INSERT INTO admin_roles(user_id,rank,added_by)
            SELECT user_id,'owner',user_id FROM admins
            ON CONFLICT(user_id) DO NOTHING""")
        # Additive migrations for databases created by earlier bot versions.
        # CREATE TABLE IF NOT EXISTS does not add columns to an existing table.
        await c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT")
        await c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT")
        await c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS access_granted BOOLEAN NOT NULL DEFAULT FALSE")
        await c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS granted_at TIMESTAMPTZ")
        await c.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now()")
        await c.execute("ALTER TABLE scam_reports ADD COLUMN IF NOT EXISTS category TEXT NOT NULL DEFAULT 'Другое'")
        await c.execute("ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS owner_user_id BIGINT")
        await c.execute("UPDATE campaigns SET owner_user_id=created_by WHERE owner_user_id IS NULL")
        await c.execute("CREATE INDEX IF NOT EXISTS campaigns_owner_idx ON campaigns(owner_user_id, id DESC)")
        await c.execute("""
            CREATE TABLE IF NOT EXISTS scam_admins (
                user_id BIGINT PRIMARY KEY,
                added_by BIGINT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            ALTER TABLE scam_reports ADD COLUMN IF NOT EXISTS details TEXT;
            ALTER TABLE scam_reports DROP CONSTRAINT IF EXISTS scam_reports_evidence_type_check;
            ALTER TABLE scam_reports ADD CONSTRAINT scam_reports_evidence_type_check
                CHECK(evidence_type IN ('photo','document','link','text'));
            CREATE TABLE IF NOT EXISTS scam_chat_alerts (
                chat_id BIGINT NOT NULL,
                user_id BIGINT NOT NULL,
                record_id BIGINT NOT NULL REFERENCES scam_records(id) ON DELETE CASCADE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY(chat_id,user_id,record_id)
            );
        """)


ADMIN_RANKS = {"owner": 100, "deputy": 90, "senior": 70, "admin": 50, "moderator": 30}
ADMIN_RANK_LABELS = {
    "owner": "Владелец", "deputy": "Заместитель владельца",
    "senior": "Старший администратор", "admin": "Администратор",
    "moderator": "Модератор",
}

async def admin_rank(user_id: int) -> str | None:
    async with pool.acquire() as c:
        row = await c.fetchrow("SELECT rank FROM admin_roles WHERE user_id=$1", user_id)
        return row["rank"] if row else None

async def has_admin_role(user_id: int) -> bool:
    return await admin_rank(user_id) is not None

async def can_manage_admin(actor_id: int, target_rank: str | None = None) -> bool:
    actor = await admin_rank(actor_id)
    if not actor:
        return False
    if actor == "owner":
        return True
    if target_rank is None:
        return actor in ("deputy", "senior")
    return ADMIN_RANKS[actor] > ADMIN_RANKS[target_rank]

async def set_admin_role(user_id: int, rank: str, added_by: int):
    if rank not in ADMIN_RANKS:
        raise ValueError("Неизвестный ранг")
    async with pool.acquire() as c:
        await c.execute("""INSERT INTO admin_roles(user_id,rank,added_by)
            VALUES($1,$2,$3) ON CONFLICT(user_id) DO UPDATE SET
            rank=EXCLUDED.rank,added_by=EXCLUDED.added_by,updated_at=now()""",
            user_id, rank, added_by)

async def remove_admin_role(user_id: int):
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute("DELETE FROM admin_roles WHERE user_id=$1", user_id)
            # Keep the legacy root-admin table consistent for removed accounts.
            await c.execute("DELETE FROM admins WHERE user_id=$1", user_id)

async def list_admin_roles():
    async with pool.acquire() as c:
        return await c.fetch("""SELECT r.user_id,r.rank,r.added_by,u.username,u.first_name
            FROM admin_roles r LEFT JOIN users u USING(user_id)
            ORDER BY CASE r.rank WHEN 'owner' THEN 1 WHEN 'deputy' THEN 2
            WHEN 'senior' THEN 3 WHEN 'admin' THEN 4 ELSE 5 END,r.user_id""")

async def is_admin(user_id: int) -> bool:
    rank = await admin_rank(user_id)
    return rank in ("owner", "deputy", "senior")

async def claim_first_admin(user_id: int) -> bool:
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute('SELECT pg_advisory_xact_lock(73519204)')
            n = await c.fetchval('SELECT count(*) FROM admins')
            if n == 0:
                await c.execute('INSERT INTO admins(user_id) VALUES($1) ON CONFLICT DO NOTHING', user_id)
                await c.execute("""INSERT INTO admin_roles(user_id,rank,added_by)
                    VALUES($1,'owner',$1) ON CONFLICT(user_id) DO NOTHING""", user_id)
                return await c.fetchval('SELECT EXISTS(SELECT 1 FROM admins WHERE user_id=$1)', user_id)
    return False

async def add_env_admins(ids: list[int]):
    # Canonical UTRONIX leadership. These assignments are authoritative.
    owner_id = 1634037980
    deputy_id = 8662336328
    async with pool.acquire() as c:
        async with c.transaction():
            # Keep legacy admins table in sync with the role-based access system.
            await c.executemany(
                'INSERT INTO admins(user_id) VALUES($1) ON CONFLICT DO NOTHING',
                [(x,) for x in {owner_id, deputy_id, *ids}]
            )
            # There is one owner. Legacy root admins are retained as senior admins,
            # while the explicitly configured owner and deputy receive fixed ranks.
            await c.execute(
                "UPDATE admin_roles SET rank='senior',updated_at=now() "
                "WHERE rank='owner' AND user_id NOT IN ($1,$2)",
                owner_id, deputy_id
            )
            await c.execute("""INSERT INTO admin_roles(user_id,rank,added_by)
                VALUES($1,'owner',$1) ON CONFLICT(user_id) DO UPDATE SET
                rank='owner',updated_at=now()""", owner_id)
            await c.execute("""INSERT INTO admin_roles(user_id,rank,added_by)
                VALUES($1,'deputy',$1) ON CONFLICT(user_id) DO UPDATE SET
                rank='deputy',updated_at=now()""", deputy_id)
            # Other IDs from ADMIN_IDS are regular admins unless already assigned.
            extras = [x for x in ids if x not in (owner_id, deputy_id)]
            if extras:
                await c.executemany("""INSERT INTO admin_roles(user_id,rank,added_by)
                    VALUES($1,'admin',$1) ON CONFLICT(user_id) DO NOTHING""",
                    [(x,) for x in extras])

async def has_access(user_id: int) -> bool:
    if await is_admin(user_id): return True
    async with pool.acquire() as c:
        return bool(await c.fetchval("SELECT access_granted FROM users WHERE user_id=$1", user_id))

async def register_user(user_id: int, username, first_name):
    async with pool.acquire() as c:
        await c.execute("INSERT INTO users(user_id,username,first_name) VALUES($1,$2,$3) ON CONFLICT(user_id) DO UPDATE SET username=EXCLUDED.username,first_name=EXCLUDED.first_name", user_id, username, first_name)

async def setting(key: str, default: str = "") -> str:
    async with pool.acquire() as c:
        return await c.fetchval("SELECT value FROM settings WHERE key=$1", key) or default

async def set_setting(key: str, value: str):
    async with pool.acquire() as c:
        await c.execute("INSERT INTO settings(key,value) VALUES($1,$2) ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", key, value)

async def create_invoice(user_id: int, amount_nano: int, invoice_code: str):
    async with pool.acquire() as c:
        return await c.fetchval("INSERT INTO payment_invoices(user_id,invoice_code,amount_nano) VALUES($1,$2,$3) RETURNING id", user_id, invoice_code, amount_nano)

async def pending_invoices():
    async with pool.acquire() as c:
        return await c.fetch("SELECT * FROM payment_invoices WHERE status='pending' AND created_at > now()-interval '24 hours' ORDER BY id")

async def mark_invoice_paid(invoice_id: int, tx_hash: str, tx_lt: str):
    async with pool.acquire() as c:
        async with c.transaction():
            row = await c.fetchrow("SELECT * FROM payment_invoices WHERE id=$1 FOR UPDATE", invoice_id)
            if not row or row["status"] != "pending": return False
            if await c.fetchval("SELECT EXISTS(SELECT 1 FROM payment_invoices WHERE tx_hash=$1)", tx_hash): return False
            await c.execute("UPDATE payment_invoices SET status='paid',tx_hash=$2,tx_lt=$3,paid_at=now() WHERE id=$1", invoice_id, tx_hash, tx_lt)
            await c.execute("UPDATE users SET access_granted=TRUE,granted_at=COALESCE(granted_at,now()) WHERE user_id=$1", row["user_id"])
            return True

async def set_access(user_id: int, enabled: bool):
    async with pool.acquire() as c:
        async with c.transaction():
            await c.execute(
                "INSERT INTO users(user_id,access_granted,granted_at) VALUES($1,$2,CASE WHEN $2 THEN now() ELSE NULL END) "
                "ON CONFLICT(user_id) DO UPDATE SET access_granted=$2,granted_at=CASE WHEN $2 THEN COALESCE(users.granted_at,now()) ELSE users.granted_at END",
                user_id, enabled
            )
            if not enabled:
                await c.execute(
                    "UPDATE campaigns SET status='completed' WHERE owner_user_id=$1 AND status IN ('active','paused')",
                    user_id
                )

async def log_event(actor_user_id: int | None, action: str, entity_type: str | None = None,
                    entity_id: str | None = None, details: dict | None = None):
    import json
    async with pool.acquire() as c:
        await c.execute(
            "INSERT INTO audit_log(actor_user_id,action,entity_type,entity_id,details) VALUES($1,$2,$3,$4,$5::jsonb)",
            actor_user_id, action, entity_type, entity_id, json.dumps(details or {}, ensure_ascii=False)
        )

async def save_template(owner_user_id: int, title: str, source_chat_id: int, source_message_id: int):
    async with pool.acquire() as c:
        return await c.fetchval(
            "INSERT INTO campaign_templates(owner_user_id,title,source_chat_id,source_message_id) VALUES($1,$2,$3,$4) RETURNING id",
            owner_user_id, title, source_chat_id, source_message_id
        )


async def admin_ids() -> list[int]:
    async with pool.acquire() as c:
        return [int(row["user_id"]) for row in await c.fetch("SELECT user_id FROM admins")]


async def is_scam_admin(user_id: int) -> bool:
    if await has_admin_role(user_id):
        return True
    async with pool.acquire() as c:
        return bool(await c.fetchval('SELECT EXISTS(SELECT 1 FROM scam_admins WHERE user_id=$1)', user_id))

async def scam_admin_ids() -> list[int]:
    async with pool.acquire() as c:
        rows = await c.fetch('SELECT user_id FROM admins UNION SELECT user_id FROM scam_admins UNION SELECT user_id FROM admin_roles ORDER BY user_id')
        return [int(row['user_id']) for row in rows]
