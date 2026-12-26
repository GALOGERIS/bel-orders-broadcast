# Bel Orders Broadcast

Telegram channel publishing bot with channel registry, copy-based publishing (no forwarded-from header), recurring campaigns, pause/resume, per-channel delivery log, and PostgreSQL persistence.

## Features
- Connect a channel by `@username` or numeric chat ID after adding the bot as an administrator with **Post Messages** permission.
- Create a campaign by sending one message to the bot; text, photo, video, GIF, and documents are supported through Telegram `copyMessage`.
- Select all connected channels or one channel.
- Schedule recurring publication at 1–12 times per hour for 1–365 days.
- Pause, resume, or finish campaigns; view delivery statistics.
- Failed/forbidden channel deliveries are logged; channels the bot can no longer post to are disabled automatically.
- PostgreSQL persistence and Docker Compose deployment.

## Important Telegram constraints
- The bot must be an administrator in each channel and have permission to post messages.
- The first account to claim an unconfigured bot becomes owner when `ADMIN_IDS` is empty. For a public-facing deployment, set `ADMIN_IDS` to your numeric Telegram user ID before starting the bot.
- Telegram rate limits apply. Keep campaign frequency reasonable; this build caps repeats at 12/hour and spaces channel sends to reduce flood errors.
- This initial version copies one Telegram message per campaign. Albums are not yet grouped into one campaign; add each album item as a separate campaign only if that is intended.
- Only publish to channels that explicitly authorized the bot. Do not use this for unsolicited spam.

## Deploy on a Linux VPS
1. Copy the project directory to the server.
2. `cp .env.example .env` and set `BOT_TOKEN` and a strong `POSTGRES_PASSWORD` (also set `DATABASE_URL` to use the same password).
3. Recommended: set `ADMIN_IDS` to your Telegram numeric user ID.
4. Run `docker compose up -d --build`.
5. Logs: `docker compose logs -f bot`.

## Backup
`docker compose exec -T db pg_dump -U broadcast broadcast > backup.sql`

## Restore
`cat backup.sql | docker compose exec -T db psql -U broadcast -d broadcast`
