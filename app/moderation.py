import asyncio
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from aiogram import F
from aiogram.types import Message, CallbackQuery, ChatMemberUpdated, ChatPermissions, InlineKeyboardMarkup, InlineKeyboardButton

log = logging.getLogger("utronix-moderation")


def _duration(value: str):
    m = re.fullmatch(r"(\d{1,4})\s*(м|мин|минут|ч|час|часа|часов|д|дн|день|дня|дней)", (value or "").strip().lower())
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2)
    seconds = n * (60 if unit in ("м", "мин", "минут") else 3600 if unit in ("ч", "час", "часа", "часов") else 86400)
    return seconds if 60 <= seconds <= 366 * 86400 else None


async def _is_chat_admin(bot, chat_id, user_id):
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in ("creator", "administrator")
    except Exception:
        return False


async def _resolve_target(message: Message, args: list[str], db):
    if message.reply_to_message and message.reply_to_message.from_user:
        u = message.reply_to_message.from_user
        return u.id, u.username, args
    if not args:
        return None, None, args
    token = args[0].strip()
    if token.isdigit():
        return int(token), None, args[1:]
    username = token.lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9_]{5,32}", username):
        return None, None, args
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow("""SELECT user_id, username FROM (
            SELECT user_id, username, 1 AS priority FROM chat_seen_members WHERE lower(username)=$1
            UNION ALL SELECT user_id, username, 2 AS priority FROM users WHERE lower(username)=$1
        ) q ORDER BY priority LIMIT 1""", username)
    if row:
        return int(row["user_id"]), row["username"], args[1:]
    # Bot API cannot resolve arbitrary usernames. Use the explicitly authorized
    # MTProto user session when configured; never infer or guess a numeric ID.
    try:
        from .mtproto import resolve_username
        resolved = await resolve_username(username)
        if resolved:
            return resolved["id"], resolved.get("username") or username, args[1:]
    except Exception:
        log.exception("MTProto username resolution failed for @%s", username)
    return None, None, args[1:]


async def _log(db, actor, action, chat_id, target, reason="", extra=None):
    data = {"chat_id": chat_id, "target_id": target, "reason": reason}
    if extra:
        data.update(extra)
    await db.log_event(actor, action, "telegram_user", str(target), data)


_MODERATION_QUOTES = {
    "бан": "Безопасность сообщества начинается с соблюдения правил.",
    "разбан": "Каждый заслуживает возможности вернуться к диалогу.",
    "кик": "Порядок в сообществе — общая ответственность.",
    "мут": "Пауза в общении помогает сохранить порядок.",
    "размут": "Голос снова открыт — продолжайте общение уважительно.",
    "варн": "Предупреждение — возможность исправить ситуацию.",
    "снять варн": "Ошибки можно исправить, а правила важно помнить.",
    "глобан": "Правила едины во всех подключённых сообществах.",
    "снять глобан": "Решение пересмотрено — доступ восстановлен.",
}


def _quote(action: str) -> str:
    phrase = _MODERATION_QUOTES.get(action)
    return f"\n\n<blockquote>“{phrase}”</blockquote>" if phrase else ""


def register_moderation(dp, bot, db):
    async def membership(event: ChatMemberUpdated):
        chat = event.chat
        if chat.type not in ("group", "supergroup"):
            return
        status = event.new_chat_member.status
        active = status == "administrator"
        async with db.pool.acquire() as conn:
            await conn.execute("""INSERT INTO moderation_chats(chat_id,title,chat_type,active)
                VALUES($1,$2,$3,$4) ON CONFLICT(chat_id) DO UPDATE SET title=EXCLUDED.title,
                chat_type=EXCLUDED.chat_type,active=EXCLUDED.active,updated_at=now()""",
                chat.id, chat.title or "", chat.type, active)
            await conn.execute("""INSERT INTO group_moderation_settings(chat_id,enabled)
                VALUES($1,TRUE) ON CONFLICT(chat_id) DO NOTHING""", chat.id)
            bans = await conn.fetch("SELECT user_id FROM global_bans WHERE revoked_at IS NULL") if active else []
        for row in bans:
            try:
                await bot.ban_chat_member(chat.id, row["user_id"])
            except Exception:
                log.info("Could not apply existing global ban chat=%s user=%s", chat.id, row["user_id"])

    async def new_member(event: ChatMemberUpdated):
        if event.chat.type not in ("group", "supergroup"):
            return
        new = event.new_chat_member
        old_status = event.old_chat_member.status
        was_out = old_status in ("left", "kicked") or (old_status == "restricted" and not getattr(event.old_chat_member, "is_member", False))
        if not was_out or new.status not in ("member", "restricted") or new.user.is_bot:
            return
        async with db.pool.acquire() as conn:
            await conn.execute("""INSERT INTO chat_seen_members(chat_id,user_id,username,first_name)
                VALUES($1,$2,$3,$4) ON CONFLICT(chat_id,user_id) DO UPDATE SET
                username=EXCLUDED.username,first_name=EXCLUDED.first_name,last_seen_at=now()""",
                event.chat.id,new.user.id,new.user.username,new.user.first_name)
            globally_banned = await conn.fetchval(
                "SELECT EXISTS(SELECT 1 FROM global_bans WHERE user_id=$1 AND revoked_at IS NULL)", new.user.id)
            settings = await conn.fetchrow(
                "SELECT * FROM group_moderation_settings WHERE chat_id=$1 AND enabled=TRUE AND captcha=TRUE",
                event.chat.id)
        if globally_banned:
            try:
                await bot.ban_chat_member(event.chat.id, new.user.id)
                await bot.send_message(event.chat.id, "<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Участник заблокирован по глобальному списку UTRONIX.")
            except Exception:
                log.exception("Global ban enforcement failed chat=%s user=%s", event.chat.id, new.user.id)
            return
        if not settings:
            return
        try:
            await bot.restrict_chat_member(event.chat.id, new.user.id, permissions=ChatPermissions(can_send_messages=False))
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="⭐ Я не бот", callback_data=f"modcaptcha:{new.user.id}:{event.chat.id}")
            ]])
            await bot.send_message(event.chat.id,
                f"👋 {html.escape(new.user.full_name)}, подтвердите, что вы человек, в течение 2 минут.", reply_markup=kb)
            await asyncio.sleep(120)
            member = await bot.get_chat_member(event.chat.id, new.user.id)
            if member.status == "restricted":
                await bot.ban_chat_member(event.chat.id, new.user.id)
                await bot.send_message(event.chat.id, "<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Участник не прошёл проверку и был удалён.")
        except Exception:
            log.exception("Captcha failed chat=%s user=%s", event.chat.id, new.user.id)

    async def captcha_callback(c: CallbackQuery):
        try:
            target_id, chat_id = map(int, c.data.split(":")[1:3])
        except Exception:
            return await c.answer("Проверка недействительна.", show_alert=True)
        if c.from_user.id != target_id:
            return await c.answer("Эта проверка предназначена другому участнику.", show_alert=True)
        try:
            await bot.restrict_chat_member(chat_id, target_id, permissions=ChatPermissions(
                can_send_messages=True, can_send_audios=True, can_send_documents=True,
                can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
                can_add_web_page_previews=True))
            await c.message.edit_text("<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Проверка пройдена. Добро пожаловать!")
            await c.answer("Готово")
        except Exception:
            await c.answer("Не удалось снять ограничения.", show_alert=True)

    async def automod_middleware(handler, event: Message, data: dict):
        if event.chat.type in ("group", "supergroup") and event.from_user and not event.from_user.is_bot:
            try:
                async with db.pool.acquire() as conn:
                    settings = await conn.fetchrow(
                        "SELECT * FROM group_moderation_settings WHERE chat_id=$1 AND enabled=TRUE", event.chat.id)
                    if settings:
                        await conn.execute("""INSERT INTO chat_seen_members(chat_id,user_id,username,first_name)
                            VALUES($1,$2,$3,$4) ON CONFLICT(chat_id,user_id) DO UPDATE SET
                            username=EXCLUDED.username,first_name=EXCLUDED.first_name,last_seen_at=now()""",
                            event.chat.id,event.from_user.id,event.from_user.username,event.from_user.first_name)
                if settings and not await _is_chat_admin(bot, event.chat.id, event.from_user.id) and not await db.has_admin_role(event.from_user.id):
                    value = event.text or event.caption or ""
                    violation = None
                    if settings["anti_links"] and re.search(r"(https?://|t\.me/|www\.)", value, re.I):
                        violation = "Запрещённые ссылки"
                    if settings["anti_flood"] and not violation:
                        async with db.pool.acquire() as conn:
                            await conn.execute("INSERT INTO moderation_message_events(chat_id,user_id,message_text) VALUES($1,$2,$3)",
                                               event.chat.id, event.from_user.id, value[:500])
                            recent = await conn.fetchval("""SELECT count(*) FROM moderation_message_events
                                WHERE chat_id=$1 AND user_id=$2 AND created_at>now()-interval '8 seconds'""",
                                event.chat.id, event.from_user.id)
                            await conn.execute("DELETE FROM moderation_message_events WHERE created_at<now()-interval '2 days'")
                        if recent >= 7:
                            violation = "Флуд"
                    if violation:
                        try:
                            await event.delete()
                        except Exception:
                            return await handler(event, data)
                        async with db.pool.acquire() as conn:
                            await conn.execute("""INSERT INTO moderation_warnings(chat_id,user_id,moderator_id,reason)
                                VALUES($1,$2,0,$3)""", event.chat.id, event.from_user.id, violation)
                            count = await conn.fetchval("""SELECT count(*) FROM moderation_warnings
                                WHERE chat_id=$1 AND user_id=$2 AND active=TRUE""", event.chat.id, event.from_user.id)
                        await db.log_event(None, "auto_moderation", "telegram_user", str(event.from_user.id),
                                           {"chat_id": event.chat.id, "reason": violation, "count": count})
                        if count >= int(settings["warn_limit"]):
                            try:
                                await bot.restrict_chat_member(event.chat.id, event.from_user.id,
                                    permissions=ChatPermissions(can_send_messages=False),
                                    until_date=datetime.now(timezone.utc) + timedelta(hours=1))
                            except Exception:
                                log.exception("Automod mute failed chat=%s user=%s", event.chat.id, event.from_user.id)
                        try:
                            await bot.send_message(event.chat.id,
                                f"<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Сообщение удалено: {violation}. Предупреждений: {count}/{settings['warn_limit']}.")
                        except Exception:
                            pass
            except Exception:
                log.exception("Automod middleware error chat=%s", event.chat.id)
        return await handler(event, data)

    async def commands(m: Message):
        if not m.from_user:
            return
        match = re.match(r"^(инфо|админ|бан|разбан|мут|размут|кик|варн|снять варн|глобан|снять глобан|глоразбан|модерация|антиссылки|антифлуд|капча)(?:\s+(.*))?$",
                         (m.text or "").strip(), re.I | re.S)
        if not match:
            return
        command = match.group(1).lower()
        if command == "глоразбан":
            command = "снять глобан"
        args = (match.group(2) or "").split()
        global_cmd = command in ("глобан", "снять глобан")
        if command == "инфо":
            target_id, username, remaining = await _resolve_target(m, args, db)
            if not target_id:
                return await m.reply("Ответьте командой «Инфо» на сообщение пользователя или укажите его @username / Telegram ID.")
            async with db.pool.acquire() as conn:
                seen = await conn.fetchrow(
                    "SELECT username,first_name,first_seen_at,last_seen_at FROM chat_seen_members WHERE chat_id=$1 AND user_id=$2",
                    m.chat.id, target_id)
                warnings = await conn.fetchval(
                    "SELECT count(*) FROM moderation_warnings WHERE chat_id=$1 AND user_id=$2 AND active=TRUE",
                    m.chat.id, target_id)
                global_banned = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM global_bans WHERE user_id=$1 AND revoked_at IS NULL)", target_id)
                account = await conn.fetchrow(
                    "SELECT username,first_name FROM users WHERE user_id=$1", target_id)
            username = username or (seen["username"] if seen else None) or (account["username"] if account else None)
            first_name = (seen["first_name"] if seen else None) or (account["first_name"] if account else None)
            member_status = "Не удалось получить статус"
            try:
                member = await bot.get_chat_member(m.chat.id, target_id)
                member_status = {"creator":"Создатель группы","administrator":"Администратор","member":"Участник",
                                 "restricted":"Ограничен","left":"Не состоит в группе","kicked":"Заблокирован"}.get(member.status, str(member.status))
                first_name = getattr(member.user, "first_name", None) or first_name
                username = getattr(member.user, "username", None) or username
            except Exception:
                pass
            display = ("@" + username) if username else (first_name or "Пользователь")
            first_seen = seen["first_seen_at"].astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК") if seen and seen["first_seen_at"] else "Нет данных"
            last_seen = seen["last_seen_at"].astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК") if seen and seen["last_seen_at"] else "Нет данных"
            global_status = (
                '<tg-emoji emoji-id="6208229704286084834">🌐</tg-emoji> Глобальная блокировка активна'
                if global_banned else
                '<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Глобальной блокировки нет'
            )
            card = (
                '<tg-emoji emoji-id="6208548004312391573">👤</tg-emoji> <b>КАРТОЧКА ПОЛЬЗОВАТЕЛЯ</b>\\n'
                f'<b>{html.escape(display)}</b>\\n'
                f'<tg-emoji emoji-id="6210520695676346836">🆔</tg-emoji> <b>ID:</b> <code>{target_id}</code>\\n'
                f'<tg-emoji emoji-id="6208265077636734644">🏷</tg-emoji> <b>Статус:</b> <b>{html.escape(member_status)}</b>\\n'
                f'<tg-emoji emoji-id="5296482716567495148">⌛</tg-emoji> <b>Первый вход:</b> <b>{first_seen}</b>\\n'
                f'<tg-emoji emoji-id="6208759007465709014">🕒</tg-emoji> <b>Последняя активность:</b> <b>{last_seen}</b>\\n\\n'
                '<tg-emoji emoji-id="6208481732967014311">💎</tg-emoji> <b>БЕЗОПАСНОСТЬ</b>\\n'
                f'<tg-emoji emoji-id="5258382581375723416">⚠️</tg-emoji> <b>Активных предупреждений:</b> <b>{warnings or 0}</b>\\n'
                f'{global_status}'
            )
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔵 Открыть Telegram-профиль", url=f"https://t.me/{username}")]
            ]) if username else None
            try:
                photos = await bot.get_user_profile_photos(target_id, limit=1)
                if photos.total_count and photos.photos:
                    return await m.reply_photo(photos.photos[0][-1].file_id, caption=card, reply_markup=keyboard)
            except Exception:
                log.exception("Could not load user card avatar user_id=%s", target_id)
            return await m.reply(card, reply_markup=keyboard)
        if command == "админ":
            if m.chat.type != "private":
                return await m.reply("Управление рангами доступно только в личном чате с ботом.")
            if len(args) < 1:
                return await m.reply("Команды: Админ список | Админ добавить @username ранг | Админ снять @username")
            actor_rank = await db.admin_rank(m.from_user.id)
            if args[0].lower() == "список":
                if not actor_rank:
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Нет доступа.")
                rows = await db.list_admin_roles()
                lines = ["<b>Команда UTRONIX</b>"]
                for row in rows:
                    name = ("@" + row["username"]) if row["username"] else (row["first_name"] or str(row["user_id"]))
                    rank_icons = {"owner": '<tg-emoji emoji-id=\"5307554373457440075\">💎</tg-emoji>', "deputy": '<tg-emoji emoji-id=\"6208265077636734644\">🤝</tg-emoji>', "senior": '<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji>', "admin": '<tg-emoji emoji-id=\"6208637408351625817\">💼</tg-emoji>', "moderator": '<tg-emoji emoji-id=\"6208463367686856292\">📢</tg-emoji>'}
                    lines.append(f"{rank_icons.get(row['rank'], '')} <b>{db.ADMIN_RANK_LABELS[row['rank']]}</b> — {html.escape(name)} (<code>{row['user_id']}</code>)")
                return await m.reply("\n".join(lines) if len(lines) > 1 else "Список администраторов пуст.")
            if args[0].lower() == "добавить":
                if len(args) < 3 and not m.reply_to_message:
                    return await m.reply("Формат: Админ добавить @username ранг (или ответом на сообщение: Админ добавить ранг).\nРанги: заместитель, старший, администратор, модератор.")
                if not actor_rank:
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Управлять администраторами может только владелец, заместитель или старший администратор.")
                aliases = {"владелец":"owner","заместитель":"deputy","зам":"deputy","старший":"senior","старший_администратор":"senior","администратор":"admin","админ":"admin","модератор":"moderator","модер":"moderator"}
                rank = aliases.get(args[-1].lower())
                target_args = args[1:-1]
                target_id, username, remaining = await _resolve_target(m, target_args, db)
                if not target_id:
                    return await m.reply("Не удалось определить ID. Укажите @username, Telegram ID или ответьте на сообщение пользователя.")
                if not rank:
                    return await m.reply("Неизвестный ранг. Доступны: заместитель, старший, администратор, модератор.")
                if rank == "owner":
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Назначить владельца можно только вручную в базе. Защита от передачи владения.")
                if db.ADMIN_RANKS[rank] >= db.ADMIN_RANKS[actor_rank]:
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Нельзя назначить ранг равный или выше собственного.")
                current = await db.admin_rank(target_id)
                if current == "owner":
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Владельца нельзя изменить.")
                await db.set_admin_role(target_id, rank, m.from_user.id)
                await db.register_user(target_id, username, "")
                await db.log_event(m.from_user.id,"admin_role_assigned","admin",str(target_id),{"rank":rank})
                return await m.reply(f"<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Пользователь <code>{target_id}</code> добавлен: <b>{db.ADMIN_RANK_LABELS[rank]}</b>. Доступ сразу открыт к модерации групп и SCAM BASE.")
            if args[0].lower() == "снять":
                if len(args) < 2 and not m.reply_to_message:
                    return await m.reply("Формат: Админ снять @username (или ответом на сообщение: Админ снять)")
                if not actor_rank:
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Нет доступа.")
                target_id, username, _ = await _resolve_target(m, args[1:], db)
                if not target_id:
                    return await m.reply("Не удалось определить пользователя.")
                target_rank = await db.admin_rank(target_id)
                if not target_rank:
                    return await m.reply("Этот пользователь не является администратором.")
                if target_rank == "owner" or db.ADMIN_RANKS[actor_rank] <= db.ADMIN_RANKS[target_rank]:
                    return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Нельзя снять администратора с равным или более высоким рангом.")
                await db.remove_admin_role(target_id)
                await db.log_event(m.from_user.id,"admin_role_removed","admin",str(target_id),{"old_rank":target_rank})
                return await m.reply(f"<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Права администратора сняты с <code>{target_id}</code> во всех разделах.")
            return await m.reply("Неизвестная команда. Используйте: Админ список / добавить / снять.")
        if m.chat.type not in ("group", "supergroup") and not global_cmd:
            return
        if global_cmd:
            if not await db.is_admin(m.from_user.id):
                return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Глобальная модерация доступна владельцу, заместителю и старшему администратору.")
        elif not (await _is_chat_admin(bot, m.chat.id, m.from_user.id) or await db.has_admin_role(m.from_user.id)):
            return await m.reply("<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Команда доступна администраторам этой группы и команде UTRONIX.")

        if command == "модерация":
            if not args or args[0].lower() not in ("включить", "выключить"):
                return await m.reply("Формат: Модерация включить / Модерация выключить")
            enabled = args[0].lower() == "включить"
            async with db.pool.acquire() as conn:
                await conn.execute("""INSERT INTO moderation_chats(chat_id,title,chat_type,active)
                    VALUES($1,$2,$3,TRUE) ON CONFLICT(chat_id) DO UPDATE SET active=TRUE,updated_at=now()""",
                    m.chat.id, m.chat.title or "", m.chat.type)
                await conn.execute("""INSERT INTO group_moderation_settings(chat_id,enabled) VALUES($1,$2)
                    ON CONFLICT(chat_id) DO UPDATE SET enabled=$2,updated_at=now()""", m.chat.id, enabled)
            await _log(db, m.from_user.id, "moderation_toggle", m.chat.id, 0, extra={"enabled": enabled})
            return await m.reply("<tg-emoji emoji-id=\"6208732198279847906\">⚙️</tg-emoji> Модерация " + ("включена." if enabled else "выключена.") +
                                 " Настройки: Антиссылки включить, Антифлуд включить, Капча включить.")
        if command in ("антиссылки", "антифлуд", "капча"):
            if not args or args[0].lower() not in ("включить", "выключить"):
                return await m.reply(f"Формат: {command.capitalize()} включить / выключить")
            column = {"антиссылки": "anti_links", "антифлуд": "anti_flood", "капча": "captcha"}[command]
            async with db.pool.acquire() as conn:
                enabled = await conn.fetchval("SELECT enabled FROM group_moderation_settings WHERE chat_id=$1", m.chat.id)
                if not enabled:
                    return await m.reply("Сначала включите модерацию: Модерация включить")
                await conn.execute(f"UPDATE group_moderation_settings SET {column}=$2,updated_at=now() WHERE chat_id=$1",
                                   m.chat.id, args[0].lower() == "включить")
            return await m.reply(f"Настройка «{command}» обновлена.")

        target_id, username, remaining = await _resolve_target(m, args, db)
        if global_cmd:
            if not target_id:
                return await m.reply("Не удалось определить Telegram ID. Укажите известный боту @username/ID или ответьте на сообщение пользователя.")
            reason = " ".join(remaining).strip() or None
            if command == "глобан":
                async with db.pool.acquire() as conn:
                    existed = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM scam_records WHERE target_id=$1 AND category='Глобальный бан — решение администратора')", target_id)
                    await conn.execute("""INSERT INTO global_bans(user_id,username,reason,banned_by,revoked_at)
                        VALUES($1,$2,$3,$4,NULL) ON CONFLICT(user_id) DO UPDATE SET username=EXCLUDED.username,
                        reason=EXCLUDED.reason,banned_by=EXCLUDED.banned_by,created_at=now(),revoked_at=NULL""",
                        target_id, username, reason or "Глобальная блокировка по решению администратора", m.from_user.id)
                    await conn.execute("DELETE FROM global_ban_results WHERE user_id=$1", target_id)
                    if not existed:
                        report_id = await conn.fetchval("""INSERT INTO scam_reports
                            (reporter_id,target_username,target_id,evidence,evidence_type,category,status,reviewed_by,reviewed_at)
                            VALUES($1,$2,$3,$4,'text','Глобальный бан — решение администратора','approved',$1,now()) RETURNING id""",
                            m.from_user.id, username, target_id, "Глобальная блокировка." + ((" Причина: " + reason) if reason else ""))
                        await conn.execute("""INSERT INTO scam_records(target_username,target_id,category,source_report_id)
                            VALUES($1,$2,'Глобальный бан — решение администратора',$3) ON CONFLICT(source_report_id) DO NOTHING""",
                            username, target_id, report_id)
                    chats = await conn.fetch("SELECT chat_id,title FROM moderation_chats WHERE active=TRUE ORDER BY chat_id")
                success, failures = 0, []
                for chat in chats:
                    try:
                        await bot.ban_chat_member(chat["chat_id"], target_id)
                        status, error = "заблокирован", None
                        success += 1
                    except Exception as exc:
                        status, error = "ошибка", str(exc)[:400]
                        failures.append((chat["title"] or str(chat["chat_id"]), error))
                    async with db.pool.acquire() as conn:
                        await conn.execute("""INSERT INTO global_ban_results(user_id,chat_id,status,error)
                            VALUES($1,$2,$3,$4) ON CONFLICT(user_id,chat_id) DO UPDATE SET
                            status=EXCLUDED.status,error=EXCLUDED.error,updated_at=now()""",
                            target_id, chat["chat_id"], status, error)
                await _log(db, m.from_user.id, "global_ban", 0, target_id, reason or "",
                           {"username": username, "success": success, "failed": len(failures)})
                out = f"🔨 <b>Глобальная блокировка</b>\nID: <code>{target_id}</code>" + (f" (@{html.escape(username)})" if username else "")
                out += f"\nЗаблокирован в чатах: <b>{success}</b>\nОшибок: <b>{len(failures)}</b>\nЗапись добавлена в SCAM BASE."
                if reason:
                    out += f"\nПричина: {html.escape(reason)}"
                out += _quote("глобан")
                if failures:
                    out += "\n\nНе удалось:\n" + "\n".join("• " + html.escape(t) + ": " + html.escape(e[:120]) for t, e in failures[:5])
                return await m.reply(out)
            async with db.pool.acquire() as conn:
                await conn.execute("UPDATE global_bans SET revoked_at=now() WHERE user_id=$1 AND revoked_at IS NULL", target_id)
                await conn.execute("DELETE FROM scam_records WHERE target_id=$1 AND category='Глобальный бан — решение администратора'", target_id)
                chats = await conn.fetch("SELECT chat_id FROM moderation_chats WHERE active=TRUE ORDER BY chat_id")
                await conn.execute("DELETE FROM global_ban_results WHERE user_id=$1", target_id)
            success, failures = 0, []
            for chat in chats:
                try:
                    await bot.unban_chat_member(chat["chat_id"], target_id, only_if_banned=True)
                    success += 1
                except Exception as exc:
                    failures.append(str(exc)[:150])
            await _log(db, m.from_user.id, "global_unban", 0, target_id, "Снятие глобальной блокировки",
                       {"success": success, "failed": len(failures)})
            return await m.reply(f"<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Глобальная блокировка снята. Разбанено: {success}. Ошибок: {len(failures)}. Активная запись удалена из SCAM BASE; история решения сохранена." + _quote("снять глобан"))

        if not target_id:
            return await m.reply("Укажите @username или Telegram ID либо ответьте командой на сообщение пользователя.")
        if target_id == m.from_user.id:
            return await m.reply("Нельзя применить действие к самому себе.")
        if await _is_chat_admin(bot, m.chat.id, target_id):
            return await m.reply("Нельзя модерировать администратора группы.")
        reason = " ".join(remaining).strip() or None
        try:
            if command == "бан":
                await bot.ban_chat_member(m.chat.id, target_id); result = "🔨 Пользователь заблокирован."
            elif command == "разбан":
                await bot.unban_chat_member(m.chat.id, target_id, only_if_banned=True); result = "<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Блокировка снята."
            elif command == "кик":
                await bot.ban_chat_member(m.chat.id, target_id)
                await bot.unban_chat_member(m.chat.id, target_id, only_if_banned=True)
                result = "👢 Пользователь исключён из группы."
            elif command == "мут":
                requested_seconds = _duration(remaining[0] if remaining else "")
                has_explicit_duration = requested_seconds is not None
                seconds = requested_seconds or 3600
                reason = " ".join(remaining[1:] if has_explicit_duration else remaining).strip() or None
                until = datetime.now(timezone.utc) + timedelta(seconds=seconds)
                await bot.restrict_chat_member(m.chat.id, target_id,
                    permissions=ChatPermissions(can_send_messages=False), until_date=until)
                duration_label = "1 час (по умолчанию)" if not has_explicit_duration else (remaining[0])
                result = '<tg-emoji emoji-id="5375410054960795477">🔉</tg-emoji> Мут на ' + duration_label + ", до " + until.astimezone(ZoneInfo("Europe/Moscow")).strftime("%d.%m.%Y %H:%M МСК")
            elif command == "размут":
                await bot.restrict_chat_member(m.chat.id, target_id, permissions=ChatPermissions(
                    can_send_messages=True, can_send_audios=True, can_send_documents=True,
                    can_send_photos=True, can_send_videos=True, can_send_video_notes=True,
                    can_send_voice_notes=True, can_send_polls=True, can_send_other_messages=True,
                    can_add_web_page_previews=True))
                result = "<tg-emoji emoji-id=\"5375410054960795477\">🔉</tg-emoji> Ограничения сняты."
            elif command == "варн":
                async with db.pool.acquire() as conn:
                    await conn.execute("INSERT INTO moderation_warnings(chat_id,user_id,moderator_id,reason) VALUES($1,$2,$3,$4)",
                                       m.chat.id, target_id, m.from_user.id, reason or "")
                    count = await conn.fetchval("SELECT count(*) FROM moderation_warnings WHERE chat_id=$1 AND user_id=$2 AND active=TRUE",
                                                m.chat.id, target_id)
                    limit = await conn.fetchval("SELECT warn_limit FROM group_moderation_settings WHERE chat_id=$1", m.chat.id) or 3
                result = f"<tg-emoji emoji-id=\"5258382581375723416\">❗️</tg-emoji> Предупреждение {count}/{limit}."
                if count >= limit:
                    await bot.restrict_chat_member(m.chat.id, target_id,
                        permissions=ChatPermissions(can_send_messages=False),
                        until_date=datetime.now(timezone.utc) + timedelta(hours=1))
                    result += " Достигнут лимит — мут на 1 час."
            elif command == "снять варн":
                async with db.pool.acquire() as conn:
                    row = await conn.fetchrow("SELECT id FROM moderation_warnings WHERE chat_id=$1 AND user_id=$2 AND active=TRUE ORDER BY id DESC LIMIT 1",
                                              m.chat.id, target_id)
                    if row:
                        await conn.execute("UPDATE moderation_warnings SET active=FALSE WHERE id=$1", row["id"])
                result = "<tg-emoji emoji-id=\"6208304075939782420\">⭐</tg-emoji> Предупреждение снято." if row else "Активных предупреждений нет."
            else:
                return
            await _log(db, m.from_user.id, command, m.chat.id, target_id, reason or "", {"username": username})
            reason_line = f"\nПричина: {html.escape(reason)}" if reason else ""
            await m.reply(f"{result}{_quote(command)}\nID: <code>{target_id}</code>" +
                          (f" (@{html.escape(username)})" if username else "") + reason_line)
        except Exception:
            log.exception("Moderation command failed command=%s chat=%s target=%s", command, m.chat.id, target_id)
            await m.reply("❌ Не удалось выполнить действие. Проверьте права бота: блокировка и ограничение участников.")

    async def captcha_callback_router(c: CallbackQuery):
        await captcha_callback(c)

    dp.my_chat_member.register(membership)
    dp.callback_query.register(captcha_callback_router, F.data.startswith("modcaptcha:"))
    dp.message.outer_middleware(automod_middleware)
    dp.message.register(commands, F.text.regexp(
        r"(?i)^(инфо|админ|бан|разбан|мут|размут|кик|варн|снять варн|глобан|снять глобан|глоразбан|модерация|антиссылки|антифлуд|капча)(\s+.*)?$"))
    return new_member
