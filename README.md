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
- Deal tracking between two registered Telegram users: bilateral confirmation, progress, delivery, completion, dispute escalation, and administrator dispute resolution. Deal records and event history are stored in PostgreSQL.

## TON deal workflow
- Start a deal with the text command `сделка @username` (or `/deal @username`). The creator is the buyer/payer; the mentioned user is the seller.
- The deal is exclusively for TON. Both participants confirm the terms before a unique payment comment and Tonkeeper invoice are generated.
- The buyer sends the exact TON amount to the separately configured `DEALS_TON_WALLET`. The background watcher checks that deal wallet's destination, exact nanoTON amount, unique comment, and transaction hash against Toncenter data. `TON_WALLET` remains reserved for lifetime-access payments and is not changed by the deal-wallet setting. Only a verified incoming transaction changes the deal to `secured`.
- The deal card shows gross amount, commission percentage/amount, and seller net. Administrators configure the commission with `/dealcommission 3` (0–100%). The percentage is locked into each deal when it is created.
- After payment, the seller marks delivery and the buyer confirms receipt. The deal then enters `completed_pending_payout`; the commission and seller net are recorded and administrators are notified.
- Important custody limitation: incoming funds are received by the configured admin wallet. The bot currently verifies deposits and calculates the commission, but does not sign outgoing TON transfers or automatically pay the seller. A public wallet address is not enough to send funds; secure outgoing settlement requires a dedicated signing wallet and private key/seed stored only on the VPS. Until that is configured and implemented, payouts must not be represented as sent.
- Sellers can save their payout address with `/dealwallet UQ...`; administrators can inspect disputes and pending payouts with `/dealadmin`.
- Deal status cards are edited in place for each participant; if Telegram no longer permits editing, the old bot message is deleted and replaced.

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
DEALS_TON_WALLET=UQAR6FdIynscc8yqnIFTFYLrQLD6_oBg3JjuRpmlxa5eQ7Fb
TONCENTER_API_KEY=YOUR_TONCENTER_API_KEY
TONCENTER_URL=https://toncenter.com/api/v2
```


## Group moderation and global bans
- When the bot is promoted to administrator in a group, it records the group for moderation and enables the basic moderation profile. Grant it **Ban Users**, **Restrict Members**, and **Delete Messages** permissions.
- Russian text commands in groups: `Бан @username причина`, `Разбан @username`, `Мут @username 10м причина`, `Размут @username`, `Кик @username`, `Варн @username причина`, `Снять варн @username`.
- Group settings: `Модерация включить/выключить`, `Антиссылки включить/выключить`, `Антифлуд включить/выключить`, `Капча включить/выключить`.
- Main bot administrators can use `Глобан @username причина` and `Снять глобан @username`. Global bans are applied to all groups where the bot is an administrator, are enforced for future joins, are logged, and create an administrator-decision entry in SCAM BASE.
- Username lookup requires the bot to have previously seen the person in a tracked group or the person to have started the bot. Replying to the person's message or supplying their numeric Telegram ID is the reliable option. Telegram bots cannot resolve arbitrary usernames to IDs on demand.
- Automatic moderation can delete external links and repeated rapid messages. Warnings are tracked per group; reaching the configured threshold applies a one-hour mute. CAPTCHA is opt-in per group.
- Telegram API permissions and group-specific restrictions can prevent an action. Each global-ban result is recorded per group; the bot reports failures rather than claiming that every group was successfully moderated.


## Ранги команды UTRONIX

Управление ролями выполняется владельцем, заместителем или старшим администратором в личном чате с ботом:

- `Админ список`
- `Админ добавить @username заместитель`
- `Админ добавить @username старший`
- `Админ добавить @username администратор`
- `Админ добавить @username модератор`
- `Админ снять @username`

Также можно ответить на сообщение пользователя и написать `Админ добавить модератор` или `Админ снять`.

Ранги по убыванию: Владелец → Заместитель владельца → Старший администратор → Администратор → Модератор. Добавленные сотрудники сразу получают доступ к модерации подключённых групп и SCAM BASE. Глобальный бан доступен владельцу, заместителю и старшему администратору. Нельзя назначить ранг равный или выше своего; владельца нельзя снять через чат.
