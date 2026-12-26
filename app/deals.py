import asyncio
import html
import logging
import re
import secrets
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import urlencode

from aiogram import F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton

log = logging.getLogger("utronix-pulse.deals")
DIAMOND = '<tg-emoji emoji-id="5307554373457440075">💎</tg-emoji>'
BRIEFCASE = '<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji>'
STAR = '<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji>'


class DealFlow(StatesGroup):
    amount = State()


SCHEMA = """
CREATE TABLE IF NOT EXISTS deals (
 id BIGSERIAL PRIMARY KEY,
 buyer_id BIGINT NOT NULL REFERENCES users(user_id),
 seller_id BIGINT NOT NULL REFERENCES users(user_id),
 amount_text TEXT NOT NULL,
 description TEXT NOT NULL DEFAULT 'Покупка/продажа TON',
 status TEXT NOT NULL DEFAULT 'pending_confirmation',
 buyer_confirmed BOOLEAN NOT NULL DEFAULT FALSE,
 seller_confirmed BOOLEAN NOT NULL DEFAULT FALSE,
 created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
 completed_at TIMESTAMPTZ
);
ALTER TABLE users ADD COLUMN IF NOT EXISTS ton_wallet_address TEXT;
ALTER TABLE deals DROP CONSTRAINT IF EXISTS deals_status_check;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS amount_nano BIGINT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS commission_percent NUMERIC(7,4) NOT NULL DEFAULT 0;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS commission_nano BIGINT NOT NULL DEFAULT 0;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS seller_nano BIGINT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS payment_code TEXT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS tx_hash TEXT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS buyer_message_id BIGINT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS seller_message_id BIGINT;
ALTER TABLE deals ADD COLUMN IF NOT EXISTS payout_status TEXT NOT NULL DEFAULT 'not_ready';
ALTER TABLE deals ADD COLUMN IF NOT EXISTS payout_tx_hash TEXT;
ALTER TABLE deals ADD CONSTRAINT deals_status_check CHECK(status IN (
 'pending_confirmation','agreed','awaiting_payment','secured','in_progress',
 'delivered','completed','completed_pending_payout','paid_out','disputed','cancelled'
));
CREATE UNIQUE INDEX IF NOT EXISTS deals_payment_code_uidx ON deals(payment_code) WHERE payment_code IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS deals_tx_hash_uidx ON deals(tx_hash) WHERE tx_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS deals_buyer_idx ON deals(buyer_id,id DESC);
CREATE INDEX IF NOT EXISTS deals_seller_idx ON deals(seller_id,id DESC);
CREATE INDEX IF NOT EXISTS deals_status_idx ON deals(status,updated_at DESC);
CREATE INDEX IF NOT EXISTS deals_payment_watch_idx ON deals(status,created_at) WHERE status='awaiting_payment';
CREATE TABLE IF NOT EXISTS deal_events (
 id BIGSERIAL PRIMARY KEY,
 deal_id BIGINT NOT NULL REFERENCES deals(id) ON DELETE CASCADE,
 actor_id BIGINT NOT NULL,
 action TEXT NOT NULL,
 details TEXT NOT NULL DEFAULT '',
 created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS deal_events_deal_idx ON deal_events(deal_id,id);
"""


async def setup_deals(db):
    async with db.pool.acquire() as conn:
        await conn.execute(SCHEMA)


def ton_to_nano(value: str) -> int:
    amount = Decimal(value.replace(",", "."))
    if not amount.is_finite() or amount <= 0 or amount > Decimal("1000000"):
        raise ValueError("TON amount out of range")
    if amount.as_tuple().exponent < -9:
        raise ValueError("TON supports at most 9 decimal places")
    return int((amount * Decimal(1_000_000_000)).to_integral_value(rounding=ROUND_HALF_UP))


def fmt_ton(nano) -> str:
    value = Decimal(int(nano or 0)) / Decimal(1_000_000_000)
    return f"{value:.9f}".rstrip("0").rstrip(".") or "0"


def _status(row):
    return {
        "pending_confirmation": "Ожидает подтверждения условий",
        "agreed": "Условия согласованы",
        "awaiting_payment": "Ожидает оплату TON",
        "secured": "TON получены — деньги в сейфе",
        "in_progress": "Сделка выполняется",
        "delivered": "Ожидает подтверждения покупателя",
        "completed": "Завершена",
        "completed_pending_payout": "Завершена — ожидает выплаты продавцу",
        "paid_out": "Завершена, выплата отправлена",
        "disputed": "Открыт спор — решение администратора",
        "cancelled": "Отменена",
    }.get(row["status"], row["status"])


def _payment_url(wallet: str, row) -> str | None:
    if not wallet or not row["payment_code"]:
        return None
    return "https://app.tonkeeper.com/transfer/" + wallet + "?" + urlencode({
        "amount": str(row["amount_nano"]),
        "text": row["payment_code"],
    })


def _payout_url(wallet: str, row) -> str | None:
    if not wallet or not row["seller_nano"]:
        return None
    return "https://app.tonkeeper.com/transfer/" + wallet + "?" + urlencode({
        "amount": str(row["seller_nano"]),
        "text": f"PULSE-PAYOUT-{row['id']}",
    })


def _keyboard(row, uid: int, wallet: str):
    did = int(row["id"])
    buttons = []
    if row["status"] == "pending_confirmation":
        if uid == row["buyer_id"] and not row["buyer_confirmed"]:
            buttons.append([InlineKeyboardButton(text="✅ Подтвердить (покупатель)", callback_data=f"deal:confirm:{did}")])
        if uid == row["seller_id"] and not row["seller_confirmed"]:
            buttons.append([InlineKeyboardButton(text="✅ Подтвердить (продавец)", callback_data=f"deal:confirm:{did}")])
        buttons.append([InlineKeyboardButton(text="❌ Отклонить", callback_data=f"deal:reject:{did}")])
    elif row["status"] == "awaiting_payment" and uid == row["buyer_id"]:
        url = _payment_url(wallet, row)
        if url:
            buttons.append([InlineKeyboardButton(text="💎 Оплатить TON", url=url)])
    elif row["status"] == "secured":
        buttons.append([InlineKeyboardButton(text="▶️ Начать сделку", callback_data=f"deal:start:{did}")])
        buttons.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    elif row["status"] == "in_progress":
        if uid == row["seller_id"]:
            buttons.append([InlineKeyboardButton(text="📦 Товар передан", callback_data=f"deal:deliver:{did}")])
        buttons.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    elif row["status"] == "delivered":
        if uid == row["buyer_id"]:
            buttons.append([InlineKeyboardButton(text="✅ Подтвердить получение", callback_data=f"deal:complete:{did}")])
        buttons.append([InlineKeyboardButton(text="⚠️ Открыть спор", callback_data=f"deal:dispute:{did}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None


def _card(row, wallet: str):
    gross = int(row["amount_nano"] or 0)
    fee = int(row["commission_nano"] or 0)
    net = int(row["seller_nano"] if row["seller_nano"] is not None else gross - fee)
    buyer = f"@{row['buyer_username']}" if row["buyer_username"] else f"<code>{row['buyer_id']}</code>"
    seller = f"@{row['seller_username']}" if row["seller_username"] else f"<code>{row['seller_id']}</code>"
    lines = [
        f"{BRIEFCASE} <b>TON-сделка #{row['id']}</b>",
        f"Покупатель: {buyer}",
        f"Продавец: {seller}",
        "",
        f"{DIAMOND} Сумма сделки: <b>{fmt_ton(gross)} TON</b>",
        f"Комиссия ({row['commission_percent']}%): <b>{fmt_ton(fee)} TON</b>",
        f"К передаче продавцу: <b>{fmt_ton(net)} TON</b>",
        "",
        f"Статус: <b>{_status(row)}</b>",
    ]
    if row["status"] == "awaiting_payment":
        lines += ["", "Для оплаты нажмите кнопку «💎 Оплатить TON» — Tonkeeper откроет готовый перевод с суммой и комментарием. Останется только подтвердить отправку."]
    if row["status"] in ("secured", "in_progress", "delivered", "completed_pending_payout", "paid_out"):
        lines += ["", f"{STAR} <b>Оплата проверена в блокчейне TON.</b> Средства поступили на кошелёк администратора — сейф сделки."]
        if row["tx_hash"]:
            lines.append("Хеш транзакции: <code>" + html.escape(str(row["tx_hash"]))[:24] + "…</code>")
    if row["status"] == "completed_pending_payout":
        lines += ["", "Оплата продавцу выполняется администратором вручную. Автоматических списаний нет."]
    if row["status"] == "paid_out":
        lines += ["", "Администратор отметил ручную выплату продавцу."]
    return "\n".join(lines)


async def _load_deal(db, deal_id: int):
    async with db.pool.acquire() as conn:
        return await conn.fetchrow("""
            SELECT d.*,b.username AS buyer_username,s.username AS seller_username,s.ton_wallet_address AS seller_wallet
            FROM deals d JOIN users b ON b.user_id=d.buyer_id
            JOIN users s ON s.user_id=d.seller_id WHERE d.id=$1
        """, deal_id)


async def _set_message_id(db, deal_id: int, column: str, message_id: int):
    if column not in ("buyer_message_id", "seller_message_id"):
        return
    async with db.pool.acquire() as conn:
        await conn.execute(f"UPDATE deals SET {column}=$2 WHERE id=$1", deal_id, message_id)


async def _publish(bot, db, row, wallet: str):
    text = _card(row, wallet)
    for uid, column in ((row["buyer_id"], "buyer_message_id"), (row["seller_id"], "seller_message_id")):
        old_id = row[column]
        markup = _keyboard(row, uid, wallet)
        if old_id:
            try:
                await bot.edit_message_text(text, chat_id=uid, message_id=old_id, reply_markup=markup)
                continue
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    continue
                try:
                    await bot.delete_message(chat_id=uid, message_id=old_id)
                except Exception:
                    pass
        try:
            sent = await bot.send_message(uid, text, reply_markup=markup)
            await _set_message_id(db, row["id"], column, sent.message_id)
        except Exception:
            log.warning("Could not publish deal %s to participant %s", row["id"], uid, exc_info=True)


async def _replace_prompt(message: Message, state: FSMContext, text: str):
    data = await state.get_data()
    old_id = data.get("deal_prompt_id")
    if old_id:
        try:
            await message.bot.delete_message(message.chat.id, int(old_id))
        except Exception:
            pass
    sent = await message.answer(text)
    await state.update_data(deal_prompt_id=sent.message_id)


async def _find_user(db, username: str):
    async with db.pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT user_id,username,first_name FROM users WHERE lower(username)=$1 ORDER BY created_at DESC LIMIT 1",
            username.lower().lstrip("@"),
        )


async def _begin_deal(message: Message, state: FSMContext, db, username: str):
    await state.clear()
    await db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
    seller = await _find_user(db, username)
    if not seller:
        await message.answer("Не нашёл продавца. Он должен хотя бы один раз открыть бота через /start.")
        return
    if int(seller["user_id"]) == message.from_user.id:
        await message.answer("Нельзя создать сделку с самим собой.")
        return
    await state.set_state(DealFlow.amount)
    await state.update_data(seller_id=int(seller["user_id"]), deal_prompt_id=None)
    await _replace_prompt(message, state, f"💎 Укажите сумму сделки в TON для @{seller['username']}. Например: <code>12.5</code>.")


def register_deals(dp, bot, db, ton_wallet: str):
    async def open_deals(message: Message):
        await db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Создать сделку", callback_data="deals:create")],
            [InlineKeyboardButton(text="📋 Мои сделки", callback_data="deals:list")],
        ])
        await message.answer(
            f"{BRIEFCASE} <b>Покупка и продажа TON</b>\n"
            "Создание сделки, подтверждение условий, проверка оплаты в блокчейне и фиксация передачи.",
            reply_markup=kb,
        )

    @dp.message(F.text.regexp(r"(?i)^сделка\s+@([A-Za-z0-9_]{5,32})$"))
    async def deal_text_command(message: Message, state: FSMContext):
        match = re.fullmatch(r"(?i)сделка\s+@([A-Za-z0-9_]{5,32})", (message.text or "").strip())
        if match:
            await _begin_deal(message, state, db, match.group(1))

    @dp.message(Command("deal"))
    async def deal_command(message: Message, state: FSMContext):
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip().startswith("@"):
            await message.answer("Формат: <code>сделка @username</code>")
            return
        await _begin_deal(message, state, db, parts[1].strip())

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
        await callback.message.answer("Создание сделки: отправьте команду <code>сделка @username</code>.")

    @dp.message(DealFlow.amount)
    async def deal_amount(message: Message, state: FSMContext):
        raw = (message.text or "").strip()
        if not re.fullmatch(r"\d{1,12}(?:[.,]\d{1,9})?", raw):
            await _replace_prompt(message, state, "Введите только сумму в TON, например <code>12.5</code> (до 9 знаков после запятой).")
            return
        try:
            amount_nano = ton_to_nano(raw)
        except (ValueError, InvalidOperation):
            await _replace_prompt(message, state, "Сумма TON некорректна. Введите число больше нуля, максимум 9 знаков после запятой.")
            return
        data = await state.get_data()
        buyer_id = message.from_user.id
        seller_id = int(data["seller_id"])
        commission_percent = Decimal(await db.setting("deal_commission_percent", "0"))
        if commission_percent < 0 or commission_percent > 100:
            commission_percent = Decimal("0")
        commission_nano = int((Decimal(amount_nano) * commission_percent / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        seller_nano = amount_nano - commission_nano
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                deal_id = await conn.fetchval("""
                    INSERT INTO deals(buyer_id,seller_id,amount_text,description,status,
                        amount_nano,commission_percent,commission_nano,seller_nano)
                    VALUES($1,$2,$3,'Покупка/продажа TON','pending_confirmation',$4,$5,$6,$7)
                    RETURNING id
                """, buyer_id, seller_id, f"{fmt_ton(amount_nano)} TON", amount_nano,
                    commission_percent, commission_nano, seller_nano)
                await conn.execute(
                    "INSERT INTO deal_events(deal_id,actor_id,action,details) VALUES($1,$2,'created',$3)",
                    deal_id, buyer_id, f"gross={amount_nano};fee={commission_nano};net={seller_nano}",
                )
        prompt_id = data.get("deal_prompt_id")
        if prompt_id:
            try:
                await bot.delete_message(message.chat.id, int(prompt_id))
            except Exception:
                pass
        await state.clear()
        row = await _load_deal(db, deal_id)
        await _publish(bot, db, row, ton_wallet)
        await db.log_event(buyer_id, "ton_deal_created", "deal", str(deal_id), {
            "amount_nano": amount_nano, "commission_percent": str(commission_percent),
            "commission_nano": commission_nano, "seller_nano": seller_nano,
        })

    @dp.callback_query(F.data.startswith("deals:"))
    async def deal_lists(callback: CallbackQuery):
        if callback.data == "deals:list":
            await callback.answer()
            async with db.pool.acquire() as conn:
                rows = await conn.fetch("""
                    SELECT d.*,b.username AS buyer_username,s.username AS seller_username
                    FROM deals d JOIN users b ON b.user_id=d.buyer_id
                    JOIN users s ON s.user_id=d.seller_id
                    WHERE d.buyer_id=$1 OR d.seller_id=$1 ORDER BY d.id DESC LIMIT 15
                """, callback.from_user.id)
            if not rows:
                await callback.message.answer("У вас пока нет TON-сделок.")
            else:
                for row in rows:
                    await _publish(bot, db, row, ton_wallet)
            return
        await callback.answer("Неизвестный раздел", show_alert=True)

    async def action(callback: CallbackQuery, kind: str):
        try:
            deal_id = int(callback.data.split(":")[2])
        except (ValueError, IndexError):
            await callback.answer("Некорректная сделка", show_alert=True)
            return
        uid = callback.from_user.id
        changed = False
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if not row or uid not in (row["buyer_id"], row["seller_id"]):
                    await callback.answer("Сделка не найдена или нет доступа", show_alert=True)
                    return
                status = row["status"]
                if kind == "confirm" and status == "pending_confirmation":
                    column = "buyer_confirmed" if uid == row["buyer_id"] else "seller_confirmed"
                    await conn.execute(f"UPDATE deals SET {column}=TRUE,updated_at=now() WHERE id=$1", deal_id)
                    updated = await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)
                    if updated["buyer_confirmed"] and updated["seller_confirmed"]:
                        code = "PULSE-DEAL-" + str(deal_id) + "-" + secrets.token_hex(5).upper()
                        await conn.execute("""
                            UPDATE deals SET status='awaiting_payment',payment_code=$2,updated_at=now()
                            WHERE id=$1
                        """, deal_id, code)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,'terms_confirmed')", deal_id, uid)
                    changed = True
                elif kind == "reject" and status == "pending_confirmation":
                    await conn.execute("UPDATE deals SET status='cancelled',updated_at=now() WHERE id=$1", deal_id)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,'rejected')", deal_id, uid)
                    changed = True
                elif kind == "start" and status == "secured":
                    await conn.execute("UPDATE deals SET status='in_progress',updated_at=now() WHERE id=$1", deal_id)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,'started')", deal_id, uid)
                    changed = True
                elif kind == "deliver" and status == "in_progress" and uid == row["seller_id"]:
                    await conn.execute("UPDATE deals SET status='delivered',updated_at=now() WHERE id=$1", deal_id)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,'delivered')", deal_id, uid)
                    changed = True
                elif kind == "complete" and status == "delivered" and uid == row["buyer_id"]:
                    await conn.execute("UPDATE deals SET status='completed_pending_payout',payout_status='manual_required',completed_at=now(),updated_at=now() WHERE id=$1", deal_id)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action,details) VALUES($1,$2,'buyer_confirmed_receipt','payout_not_signed')", deal_id, uid)
                    changed = True
                elif kind == "dispute" and status in ("awaiting_payment", "secured", "in_progress", "delivered"):
                    await conn.execute("UPDATE deals SET status='disputed',updated_at=now() WHERE id=$1", deal_id)
                    await conn.execute("INSERT INTO deal_events(deal_id,actor_id,action) VALUES($1,$2,'disputed')", deal_id, uid)
                    changed = True
                else:
                    await callback.answer("Это действие сейчас недоступно", show_alert=True)
                    return
                updated = await conn.fetchrow("SELECT * FROM deals WHERE id=$1", deal_id)
        await callback.answer("Сохранено")
        row = await _load_deal(db, deal_id)
        await _publish(bot, db, row, ton_wallet)
        if row["status"] == "disputed":
            for admin_id in await db.admin_ids():
                try:
                    await bot.send_message(admin_id, "⚠️ <b>Спор по TON-сделке</b>\n\n" + _card(row, ton_wallet))
                except Exception:
                    log.warning("Could not notify admin %s about deal dispute", admin_id)
        if row["status"] == "completed_pending_payout":
            for admin_id in await db.admin_ids():
                try:
                    await bot.send_message(admin_id,
                        "💼 <b>Требуется выплата по TON-сделке</b>\n"
                        f"Сделка #{deal_id}\n"
                        f"Комиссия к удержанию: {fmt_ton(row['commission_nano'])} TON\n"
                        f"Продавцу: {fmt_ton(row['seller_nano'])} TON\n"
                        f"Кошелёк продавца: {row['seller_wallet'] or 'не указан'}\n"
                        "Автоматических выплат нет. Отправь TON продавцу вручную через кнопку ниже; после отправки отметь сделку командой /dealpaid ID.",
                        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                            [InlineKeyboardButton(text="💎 Перевести продавцу вручную",
                                                  url=_payout_url(row["seller_wallet"], row))]
                        ]) if _payout_url(row["seller_wallet"], row) else None)
                except Exception:
                    log.warning("Could not notify admin about payout %s", deal_id)
        await db.log_event(uid, f"ton_deal_{kind}", "deal", str(deal_id), {"status": row["status"]})

    for kind in ("confirm", "reject", "start", "deliver", "complete", "dispute"):
        async def handler(callback: CallbackQuery, _kind=kind):
            await action(callback, _kind)
        dp.callback_query.register(handler, F.data.startswith(f"deal:{kind}:"))

    @dp.message(Command("dealcommission"))
    async def set_commission(message: Message):
        if not await db.is_admin(message.from_user.id):
            return
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2:
            current = await db.setting("deal_commission_percent", "0")
            await message.answer(f"Текущая комиссия: <b>{current}%</b>\nФормат: <code>/dealcommission 3</code>")
            return
        try:
            value = Decimal(parts[1].replace(",", "."))
        except InvalidOperation:
            value = Decimal("-1")
        if not value.is_finite() or value < 0 or value > 100:
            await message.answer("Комиссия должна быть от 0 до 100%.")
            return
        await db.set_setting("deal_commission_percent", str(value))
        await message.answer(f"{STAR} Комиссия TON-сделок установлена: <b>{value}%</b>.")

    @dp.message(Command("dealpaid"))
    async def mark_manual_payout(message: Message):
        if not await db.is_admin(message.from_user.id):
            return
        parts = (message.text or "").split(maxsplit=2)
        if len(parts) < 2 or not parts[1].isdigit():
            await message.answer("Формат: <code>/dealpaid ID</code> — после личного перевода продавцу.")
            return
        deal_id = int(parts[1])
        tx_hash = parts[2].strip() if len(parts) == 3 else None
        async with db.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal_id)
                if not row or row["status"] != "completed_pending_payout":
                    await message.answer("Сделка не найдена или не ожидает ручную выплату.")
                    return
                await conn.execute(
                    """UPDATE deals SET status='paid_out',payout_status='manual_sent',
                       payout_tx_hash=$2,updated_at=now() WHERE id=$1""",
                    deal_id, tx_hash
                )
                await conn.execute(
                    """INSERT INTO deal_events(deal_id,actor_id,action,details)
                       VALUES($1,$2,'manual_payout_marked',$3)""",
                    deal_id, message.from_user.id, f"tx_hash={tx_hash or 'not_provided'}"
                )
        row = await _load_deal(db, deal_id)
        await _publish(bot, db, row, ton_wallet)
        await message.answer(f"✅ Ручная выплата по сделке #{deal_id} отмечена.")
        await db.log_event(message.from_user.id, "ton_deal_manual_payout", "deal", str(deal_id),
                           {"tx_hash": tx_hash or ""})

    @dp.message(Command("dealwallet"))
    async def set_seller_wallet(message: Message):
        await db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) != 2 or not re.fullmatch(r"[EU]Q[A-Za-z0-9_-]{46}", parts[1].strip()):
            await message.answer("Формат: <code>/dealwallet UQ...</code> — укажите TON-адрес для получения выплат.")
            return
        async with db.pool.acquire() as conn:
            await conn.execute("UPDATE users SET ton_wallet_address=$2 WHERE user_id=$1", message.from_user.id, parts[1].strip())
        await message.answer(f"{DIAMOND} TON-кошелёк для выплат сохранён.")

    @dp.message(Command("dealadmin"))
    async def deal_admin_command(message: Message):
        if not await db.is_admin(message.from_user.id):
            return
        async with db.pool.acquire() as conn:
            rows = await conn.fetch("""
                SELECT d.*,b.username AS buyer_username,s.username AS seller_username,s.ton_wallet_address
                FROM deals d JOIN users b ON b.user_id=d.buyer_id
                JOIN users s ON s.user_id=d.seller_id
                WHERE d.status IN ('disputed','completed_pending_payout')
                ORDER BY d.updated_at LIMIT 30
            """)
        if not rows:
            await message.answer("Нет споров или ожидающих выплат.")
            return
        for row in rows:
            extra = ""
            if row["status"] == "completed_pending_payout":
                extra = "\nКошелёк продавца: <code>" + html.escape(row["ton_wallet_address"] or "не указан") + "</code>"
            markup = None
            if row["status"] == "completed_pending_payout" and row["ton_wallet_address"]:
                payout_url = _payout_url(row["ton_wallet_address"], row)
                if payout_url:
                    markup = InlineKeyboardMarkup(inline_keyboard=[
                        [InlineKeyboardButton(text="💎 Перевести продавцу вручную", url=payout_url)]
                    ])
            await message.answer(_card(row, ton_wallet) + extra, reply_markup=markup)


async def watch_deal_payments(bot, db, ton_transactions, ton_destination_matches, extract_ton_comment, ton_wallet: str):
    while True:
        try:
            async with db.pool.acquire() as conn:
                await conn.execute("UPDATE deals SET status='cancelled',updated_at=now() WHERE status='awaiting_payment' AND created_at <= now()-interval '48 hours'")
                pending = await conn.fetch("SELECT * FROM deals WHERE status='awaiting_payment' ORDER BY id")
            if pending:
                txs = await ton_transactions()
                for deal in pending:
                    for tx in txs:
                        msg = tx.get("in_msg") or {}
                        if extract_ton_comment(msg) != deal["payment_code"]:
                            continue
                        destination = msg.get("destination") or ""
                        value = int(msg.get("value") or 0)
                        txid = tx.get("transaction_id") or {}
                        tx_hash = str(txid.get("hash") or tx.get("hash") or "")
                        tx_lt = str(txid.get("lt") or tx.get("lt") or "")
                        if not tx_hash or value != int(deal["amount_nano"]) or not ton_destination_matches(destination):
                            continue
                        paid = False
                        async with db.pool.acquire() as conn:
                            async with conn.transaction():
                                current = await conn.fetchrow("SELECT * FROM deals WHERE id=$1 FOR UPDATE", deal["id"])
                                already_used = await conn.fetchval("SELECT EXISTS(SELECT 1 FROM deals WHERE tx_hash=$1)", tx_hash)
                                if current and current["status"] == "awaiting_payment" and not already_used:
                                    await conn.execute("""
                                        UPDATE deals SET status='secured',tx_hash=$2,paid_at=now(),updated_at=now()
                                        WHERE id=$1
                                    """, deal["id"], tx_hash)
                                    await conn.execute(
                                        "INSERT INTO deal_events(deal_id,actor_id,action,details) VALUES($1,$2,'payment_confirmed',$3)",
                                        deal["id"], deal["buyer_id"], f"tx_hash={tx_hash};lt={tx_lt}",
                                    )
                                    paid = True
                        if paid:
                            row = await _load_deal(db, deal["id"])
                            await _publish(bot, db, row, ton_wallet)
                            await db.log_event(None, "ton_deal_payment_confirmed", "deal", str(deal["id"]), {"tx_hash": tx_hash, "amount_nano": value})
                        break
        except Exception:
            log.exception("TON deal payment watcher error")
        await asyncio.sleep(20)
