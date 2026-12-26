import html
import logging
import re
from decimal import Decimal, InvalidOperation

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton,
)

log = logging.getLogger("utronix-pulse.deals")


class DealFlow(StatesGroup):
    seller = State()
    amount = State()
    description = State()


SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
    id BIGSERIAL PRIMARY KEY,
    buyer_id BIGINT NOT NULL REFERENCES users(user_id),
    seller_id BIGINT NOT NULL REFERENCES users(user_id),
    amount_text TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending_confirmation'
        CHECK(status IN ('pending_confirmation','agreed','in_progress','delivered','completed','disputed','cancelled')),
    buyer_confirmed BOOLEAN NOT NULL DEFAULT FALSE,
    seller_confirmed BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ,
    CHECK(buyer_id <> seller_id)
);
CREATE INDEX IF NOT EXISTS deals_buyer_idx ON deals(buyer_id, id DESC);
CREATE INDEX IF NOT EXISTS deals_seller_idx ON deals(seller_id, id DESC);
CREATE INDEX IF NOT EXISTS deals_status_idx ON deals(status, updated_at DESC);
CREATE TABLE IF NOT EXISTS deal_events (
    id BIGSERIAL PRIMARY KEY,
    deal_id BIGINT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
    actor_id BIGINT NOT NULL,
    action TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS deal_events_deal_idx ON deal_events(deal_id, id);
"""


async def setup_deals(db):
    async with db.pool.acquire() as conn:
        await conn.execute(SCHEMA)


def _deal_card(row):
    buyer = f"#{row['buyer_id']}"
    seller = f"#{row['seller_id']}"
    status = {
        "pending_confirmation": "Ожидает подтверждения сторон",
        "agreed": "Условия согласованы",
        "in_progress": "В работе",
        "delivered": "Ожидает подтверждения покупателя",
        "completed": "Завершена",
        "disputed": "Спор — ожидает администратора",
        "cancelled": "Отменена",
    }.get(row["status"], row["status"])
    return (
        f"<b>Сделка #{row['id']}</b>\n"
        f"Покупатель: <code>{buyer}</code>\n"
        f"Продавец: <code>{seller}</code>\n"
        f"Сумма по договорённости: <b>{html.escape(row['amount_text'])}</b>\n"
        f"Описание: {html.escape(row['description'])}\n"
        f"Статус: <b>{status}</b>\n\n"
        "<i>UTRONIX PULSE фиксирует договорённость и действия сторон. Деньги бот не принимает и не удерживает.</i>"
    )


async def _notify(bot, user_id, text, reply_markup=None):
    try:
        await bot.send_message(user_id, text, reply_markup=reply_markup)
    except Exception:
        log.info("Could not notify deal participant %s", user_id, exc_info=True)


async def _get_deal(db, deal_id):
    async with db.pool.acquire() as conn:
        return await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)


def _participant(row, uid):
    return uid in (row["buyer_id"], row["seller_id"])


def _deal_keyboard(row, uid):
    did = row["id"]
    rows = []
    if row["status"] == "pending_confirmation":
        if uid == row["buyer_id"] and not row["buyer_confirmed"]:
            rows.append([InlineKeyboardButton(text="✅ Подтвердить условия (покупатель)", callback_data=f"deal:confirm:{did}")])
        if uid == row["seller_id"] and not row["seller_confirmed"]:
            rows.append([InlineKeyboardButton(text="✅ Подтвердить условия (продавец)", callback_data=f"deal:confirm:{did}")])
        rows.append([InlineKeyboardButton(text="❌ Отклонить сделку", callback_data=f"deal:reject:{did}")])
    elif row["status"] == "agreed":
        rows.append([InlineKeyboardButton(text="▶️ Начать выполнение", callback_data=f"deal:start:{did}")])
        rows.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    elif row["status"] == "in_progress":
        if uid == row["seller_id"]:
            rows.append([InlineKeyboardButton(text="📦 Отметить выполнение", callback_data=f"deal:deliver:{did}")])
        rows.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    elif row["status"] == "delivered":
        if uid == row["buyer_id"]:
            rows.append([InlineKeyboardButton(text="✅ Подтвердить завершение", callback_data=f"deal:complete:{did}")])
        rows.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def register_deals(dp, bot, db):
    async def open_deals(message: Message):
        await db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Создать сделку", callback_data="deals:create")],
            [InlineKeyboardButton(text="📋 Мои сделки", callback_data="deals:list")],
        ])
        await message.answer(
            "<b>🤝 Сделки UTRONIX PULSE</b>\n"
            "Создавайте договорённость с другим пользователем, подтверждайте условия обеими сторонами, "
            "отмечайте выполнение и открывайте спор при проблеме.\n\n"
            "<i>Это пока сервис учёта договорённостей: оплата и удержание средств через бота не выполняются.</i>",
            reply_markup=kb,
        )

    @dp.message(Command("deal"))
    async def deal_command(message: Message, state: FSMContext):
        await state.clear()
        await db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        await state.set_state(DealFlow.seller)
        await message.answer("Укажите Telegram @username или ID продавца. Он должен хотя бы раз запустить этого бота.")

    @dp.message(F.text == "🤝 Сделки")
    async def deal_menu_message(message: Message):
        await open_deals(message)

    @dp.callback_query(F.data == "deals:home")
    async def deal_home(callback: CallbackQuery):
        await callback.answer()
        await open_deals(callback.message)

    @dp.callback_query(F.data == "deals:create")
    async def deal_create(callback: CallbackQuery, state: FSMContext):
        await callback.answer()
        await state.clear()
        await db.register_user(callback.from_user.id, callback.from_user.username, callback.from_user.first_name)
        await state.set_state(DealFlow.seller)
        await callback.message.answer("Укажите Telegram @username или ID продавца. Он должен хотя бы раз запустить этого бота.")

    @dp.message(DealFlow.seller)
    async def deal_seller(message: Message, state: FSMContext):
        raw = (message.text or "").strip()
        if raw.startswith("@"):
            username = raw[1:].lower()
            async with db.pool.acquire() as conn:
                user = await conn.fetchrow(
                    "SELECT user_id,username,first_name FROM users WHERE lower(username)=$1 ORDER BY created_at DESC LIMIT 1",
                    username,
                )
        elif raw.isdigit():
            async with db.pool.acquire() as conn:
                user = await conn.fetchrow(
                    "SELECT user_id,username,first_name FROM users WHERE user_id=$1", int(raw)
                )
        else:
            user = None
        if not user:
            await message.answer("Не нашёл пользователя. Проверьте @username/ID: продавец должен запустить бота через /start.")
            return
        if int(user["user_id"]) == message.from_user.id:
            await message.answer("Нельзя создать сделку с самим собой. Укажите другого пользователя.")
            return
        await state.update_data(seller_id=int(user["user_id"]))
        await state.set_state(DealFlow.amount)
        await message.answer("Укажите сумму и валюту текстом, например: <code>150 USDT</code> или <code>2 TON</code>. Бот не принимает этот платёж.")

    @dp.message(DealFlow.amount)
    async def deal_amount(message: Message, state: FSMContext):
        amount = (message.text or "").strip()
        match = re.fullmatch(r"\\s*(\\d{1,15}(?:[.,]\\d{1,9})?)(?:\\s*([A-Za-zА-Яа-я$€₽]{1,12}))?\\s*", amount)
        if not match or len(amount) > 80:
            await message.answer("Некорректная сумма. Пример: <code>150 USDT</code>.")
            return
        try:
            numeric_amount = Decimal(match.group(1).replace(",", "."))
        except InvalidOperation:
            numeric_amount = Decimal("0")
        if not numeric_amount.is_finite() or numeric_amount <= 0:
            await message.answer("Сумма должна быть больше нуля.")
            return
        await state.update_data(amount_text=amount)
        await state.set_state(DealFlow.description)
        await message.answer("Опишите предмет сделки и условия. До 1500 символов.")

    @dp.message(DealFlow.description)
    async def deal_description(message: Message, state: FSMContext):
        description = (message.text or "").strip()
        if len(description) < 3 or len(description) > 1500:
            await message.answer("Описание должно содержать от 3 до 1500 символов.")
            return
        data = await state.get_data()
        buyer_id = message.from_user.id
        seller_id = int(data["seller_id"])
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                deal_id = await conn.fetchval(
                    """INSERT INTO deals(buyer_id,seller_id,amount_text,description)
                       VALUES($1,$2,$3,$4) RETURNING id""",
                    buyer_id, seller_id, data["amount_text"], description,
                )
                await conn.execute(
                    "INSERT INTO deal_events(deal_id,actor_id,action,details) VALUES($1,$2,'created',$3)",
                    deal_id, buyer_id, data["amount_text"],
                )
        await state.clear()
        row = await _get_deal(db, deal_id)
        text = _deal_card(row) + "\n\nПокупатель и продавец должны отдельно подтвердить условия."
        await message.answer(text, reply_markup=_deal_keyboard(row, buyer_id))
        await _notify(bot, seller_id, text, _deal_keyboard(row, seller_id))
        await message.answer(f"Сделка #{deal_id} создана. Отправил продавцу приглашение.")

    @dp.callback_query(F.data.startswith("deals:"))
    async def deal_lists(callback: CallbackQuery):
        await callback.answer()
        if callback.data == "deals:list":
            uid = callback.from_user.id
            async with db.pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM deals WHERE buyer_id=$1 OR seller_id=$1 ORDER BY id DESC LIMIT 20", uid
                )
            if not rows:
                await callback.message.answer("У вас пока нет сделок.", reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="➕ Создать сделку", callback_data="deals:create")]
                ]))
                return
            for row in rows:
                await callback.message.answer(_deal_card(row), reply_markup=_deal_keyboard(row, uid))
        elif callback.data == "deals:admin":
            if not await db.is_admin(callback.from_user.id):
                await callback.answer("Нет доступа", show_alert=True)
                return
            async with db.pool.acquire() as conn:
                rows = await conn.fetch(
                    "SELECT * FROM deals WHERE status='disputed' ORDER BY updated_at ASC LIMIT 30"
                )
            if not rows:
                await callback.message.answer("Открытых споров нет.")
                return
            for row in rows:
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="Завершить сделку", callback_data=f"deal:resolve:{row['id']}:completed")],
                    [InlineKeyboardButton(text="Закрыть без завершения", callback_data=f"deal:resolve:{row['id']}:cancelled")],
                ])
                await callback.message.answer(_deal_card(row), reply_markup=kb)

    async def participant_action(callback: CallbackQuery, action: str, new_status: str, event: str):
        try:
            deal_id = int(callback.data.split(":")[2])
        except (ValueError, IndexError):
            await callback.answer("Некорректная сделка", show_alert=True)
            return
        uid = callback.from_user.id
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if not row:
                    await callback.answer("Сделка не найдена", show_alert=True)
                    return
                if not _participant(row, uid):
                    await callback.answer("Вы не участник этой сделки", show_alert=True)
                    return
                status = row["status"]
                if action == "confirm":
                    if status != "pending_confirmation":
                        await callback.answer("Подтверждение уже закрыто", show_alert=True)
                        return
                    field = "buyer_confirmed" if uid == row["buyer_id"] else "seller_confirmed"
                    await conn.execute(f"UPDATE deals SET {field}=TRUE,updated_at=now() WHERE id=$1", deal_id)
                    updated = await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)
                    if updated["buyer_confirmed"] and updated["seller_confirmed"]:
                        await conn.execute("UPDATE deals SET status='agreed',updated_at=now() WHERE id=$1", deal_id)
                        new_status = "agreed"
                    else:
                        new_status = "pending_confirmation"
                elif action == "reject":
                    if status != "pending_confirmation":
                        await callback.answer("Эту сделку уже нельзя отклонить", show_alert=True)
                        return
                    await conn.execute("UPDATE deals SET status='cancelled',updated_at=now() WHERE id=$1", deal_id)
                elif action == "start":
                    if status != "agreed":
                        await callback.answer("Сначала обе стороны должны подтвердить условия", show_alert=True)
                        return
                    await conn.execute("UPDATE deals SET status='in_progress',updated_at=now() WHERE id=$1", deal_id)
                elif action == "deliver":
                    if status != "in_progress" or uid != row["seller_id"]:
                        await callback.answer("Отметить выполнение может продавец в активной сделке", show_alert=True)
                        return
                    await conn.execute("UPDATE deals SET status='delivered',updated_at=now() WHERE id=$1", deal_id)
                elif action == "complete":
                    if status != "delivered" or uid != row["buyer_id"]:
                        await callback.answer("Завершить сделку может покупатель после отметки продавца", show_alert=True)
                        return
                    await conn.execute("UPDATE deals SET status='completed',completed_at=now(),updated_at=now() WHERE id=$1", deal_id)
                elif action == "dispute":
                    if status not in ("agreed", "in_progress", "delivered"):
                        await callback.answer("Спор нельзя открыть на этой стадии", show_alert=True)
                        return
                    await conn.execute("UPDATE deals SET status='disputed',updated_at=now() WHERE id=$1", deal_id)
                await conn.execute(
                    "INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,$3)",
                    deal_id, uid, event,
                )
                updated = await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)
        await callback.answer("Действие сохранено")
        text = _deal_card(updated)
        for participant_id in (updated["buyer_id"], updated["seller_id"]):
            await _notify(bot, participant_id, text, _deal_keyboard(updated, participant_id))
        if updated["status"] == "disputed":
            for admin_id in await db.admin_ids():
                await _notify(bot, admin_id, "⚠️ <b>Открыт спор по сделке</b>\n\n" + text)
        await db.log_event(uid, f"deal_{event}", "deal", str(deal_id), {"status": updated["status"]})

    for action, status, event in [
        ("confirm", "pending_confirmation", "confirmed"),
        ("reject", "cancelled", "rejected"),
        ("start", "in_progress", "started"),
        ("deliver", "delivered", "delivered"),
        ("complete", "completed", "completed"),
        ("dispute", "disputed", "disputed"),
    ]:
        async def handler(callback: CallbackQuery, _action=action, _status=status, _event=event):
            await participant_action(callback, _action, _status, _event)
        dp.callback_query.register(handler, F.data.startswith(f"deal:{action}:"))

    @dp.callback_query(F.data.startswith("deal:resolve:"))
    async def deal_resolve(callback: CallbackQuery):
        if not await db.is_admin(callback.from_user.id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        try:
            _, _, deal_id, resolution = callback.data.split(":")
            deal_id = int(deal_id)
        except (ValueError, TypeError):
            await callback.answer("Некорректная команда", show_alert=True)
            return
        if resolution not in ("completed", "cancelled"):
            await callback.answer("Недопустимое решение", show_alert=True)
            return
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if not row or row["status"] != "disputed":
                    await callback.answer("Спор уже закрыт или сделка не найдена", show_alert=True)
                    return
                await conn.execute(
                    "UPDATE deals SET status=$2,completed_at=CASE WHEN $2='completed' THEN now() ELSE NULL END,updated_at=now() WHERE id=$1",
                    deal_id, resolution,
                )
                await conn.execute(
                    "INSERT INTO deal_events(deal_id,actor_id,action,details) VALUES($1,$2,'admin_resolved',$3)",
                    deal_id, callback.from_user.id, resolution,
                )
                updated = await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)
        await callback.answer("Решение администратора сохранено")
        text = "Решение администратора по спору:\n\n" + _deal_card(updated)
        await _notify(bot, updated["buyer_id"], text)
        await _notify(bot, updated["seller_id"], text)
        await db.log_event(callback.from_user.id, "deal_admin_resolved", "deal", str(deal_id), {"resolution": resolution})

    @dp.message(Command("deals"))
    async def deals_command(message: Message):
        await open_deals(message)

    @dp.message(Command("dealadmin"))
    async def deal_admin_command(message: Message):
        if not await db.is_admin(message.from_user.id):
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="⚠️ Открытые споры", callback_data="deals:admin")]
        ])
        await message.answer("<b>Управление сделками</b>", reply_markup=kb)
