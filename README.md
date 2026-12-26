# UTRONIX PULSE

UTRONIX PULSE is a Telegram publishing platform with recurring campaigns, channel management, lifetime TON access, per-user dashboards, delivery statistics, and PostgreSQL persistence.

## Features
- Connect a channel by `@username` or numeric chat ID after adding the bot as an administrator with **Post Messages** permission.
- Create campaigns from text, photos, videos, GIFs, documents, audio, voice messages, video notes, and stickers using Telegram `copyMessage`.
- Select all connected channels or one channel.
- Schedule recurring publication at 1–12 times per hour for 1–365 days.
- Pause, resume, finish, and edit campaigns; schedule a future start; view detailed campaign cards, delivery statistics, and a personal profile dashboard.
- Save campaign messages as reusable personal templates and create new campaigns from them.
- Export campaign reports to Excel (`.xlsx`), with campaign status, owner, schedule, and delivery totals.
- Review an administrator audit log of important actions.
- Retry failed deliveries manually; transient Telegram rate-limit and network errors are retried automatically, and campaign owners receive a failure summary.
- Admins can deactivate connected channels from the channel list and view platform-wide user, payment, campaign, and delivery statistics.
- Failed/forbidden channel deliveries are logged; channels the bot can no longer post to are disabled automatically.
- PostgreSQL persistence and Docker Compose deployment. New templates and audit records are added through non-destructive schema migrations.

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


## Paid user access (TON)
- Set `TON_WALLET` to the receiving wallet and configure `TONCENTER_API_KEY` in the VPS `.env` file.
- Start the bot, then the owner runs `/setprice 1.5` (example price in TON).
- Users pay once; confirmed invoices grant lifetime access. The invoice comment is unique per user/payment and the transaction hash is stored uniquely to prevent reuse.
- Admin commands: `/setprice AMOUNT`, `/grant @username`, `/revoke @username`. The target user must have started the bot at least once.
- Paid users can create and manage only their own campaigns, view their profile and publication totals, and choose from channels connected by the admin. Only admins can add channels.
- The database changes are additive; existing campaigns are assigned to their original creator and existing tables/volumes are not dropped.

Add to the server `.env`:
```env
TON_WALLET=UQDE8WeFVc-T0RSQtc6fTq5GMtSYy-9KYrfRAecliIPKGtrG
TONCENTER_API_KEY=YOUR_TONCENTER_API_KEY
TONCENTER_URL=https://toncenter.com/api/v2
```
