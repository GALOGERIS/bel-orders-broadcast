import asyncio, logging, os, html, secrets, urllib.request, urllib.parse, json, io, re
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from openpyxl import Workbook
from aiogram.types import BufferedInputFile
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, ErrorEvent
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.exceptions import TelegramRetryAfter, TelegramForbiddenError, TelegramBadRequest, TelegramNetworkError
from . import db
from .deals import register_deals, setup_deals, watch_deal_payments
from .presentation import PresentationMiddleware
from tonsdk.utils import Address

load_dotenv()
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('utronix-pulse')
TOKEN = os.environ['BOT_TOKEN']
TZ = ZoneInfo('Europe/Moscow')
SEND_DELAY = float(os.getenv('SEND_DELAY_SECONDS', '1.2'))
MAX_REPEATS = int(os.getenv('MAX_REPEATS_PER_HOUR', '12'))
MAX_DAYS = int(os.getenv('MAX_CAMPAIGN_DAYS', '365'))
TON_WALLET = os.getenv('TON_WALLET', 'UQDE8WeFVc-T0RSQtc6fTq5GMtSYy-9KYrfRAecliIPKGtrG')  # пожизненный доступ
DEALS_TON_WALLET = os.getenv('DEALS_TON_WALLET', 'UQDE8WeFVc-T0RSQtc6fTq5GMtSYy-9KYrfRAecliIPKGtrG')  # TON-сделки
TONCENTER_API_KEY = os.getenv('TONCENTER_API_KEY', '')
TONCENTER_URL = os.getenv('TONCENTER_URL', 'https://toncenter.com/api/v2')
TON_WALLET_RAW = os.getenv('TON_WALLET_RAW', '')

class Flow(StatesGroup):
    add_channel = State()
    campaign_content = State()
    campaign_title = State()
    campaign_repeats = State()
    campaign_days = State()
    campaign_targets = State()
    campaign_schedule = State()
    edit_repeats = State()
    edit_days = State()
    scam_search = State()
    scam_target = State()
    scam_category = State()
    scam_evidence = State()

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
bot.session.middleware.register(PresentationMiddleware())
dp = Dispatcher(storage=MemoryStorage())
register_deals(dp, bot, db, DEALS_TON_WALLET)

async def ask_next(m: Message, state: FSMContext, text: str, **kwargs):
    """Send the next wizard step as a real reply to the bot's previous prompt."""
    data = await state.get_data()
    prompt_id = data.get('bot_prompt_message_id')
    sent = await m.answer(text, reply_to_message_id=prompt_id, **kwargs)
    await state.update_data(bot_prompt_message_id=sent.message_id)
    return sent

from .moderation import register_moderation
moderation_member_handler = register_moderation(dp, bot, db)

async def guard(message: Message) -> bool:
    uid = message.from_user.id
    if await db.is_admin(uid): return True
    if await db.claim_first_admin(uid):
        await message.answer('Вы назначены владельцем бота. Доступ администратора закреплён за вашим Telegram ID.')
        return True
    await db.register_user(uid, message.from_user.username, message.from_user.first_name)
    return True

async def show_paywall(message: Message):
    price = await db.setting('access_price_ton', '0')
    if float(price or 0) <= 0:
        await message.answer('Доступ пока не настроен. Администратор должен установить цену через /setprice.')
        return
    await message.answer(f'<tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> <b>Доступ к UTRONIX PULSE</b>\nЦена: <b>{price} <tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> TON</b> — один раз, навсегда.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='💎 Оплатить TON', callback_data='pay_access')],
        [InlineKeyboardButton(text='🔄 Проверить оплату', callback_data='check_payment')]
    ]))

def ton_nano(value: str) -> int:
    return int(round(float(value) * 1_000_000_000))

def normalize_ton_address(value: str) -> str:
    value = (value or '').strip()
    if not value:
        return ''
    try:
        return Address(value).to_string(is_user_friendly=False).lower()
    except Exception:
        return value.lower()

def ton_destination_matches(value: str, expected_wallet: str | None = None) -> bool:
    wallet = expected_wallet or TON_WALLET
    expected = {normalize_ton_address(wallet)}
    if expected_wallet is None and TON_WALLET_RAW:
        expected.add(normalize_ton_address(TON_WALLET_RAW))
    normalized = normalize_ton_address(value)
    return bool(normalized) and normalized in expected

def extract_ton_comment(msg: dict) -> str:
    direct = msg.get('message')
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    decoded = msg.get('decoded_body')
    if isinstance(decoded, str):
        return decoded.strip()
    if isinstance(decoded, dict):
        for key in ('text', 'comment', 'value'):
            value = decoded.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ''


async def ton_transactions(address: str | None = None):
    target_wallet = address or TON_WALLET
    def request():
        query = urllib.parse.urlencode({'address': target_wallet, 'limit': 100})
        headers = {'Accept': 'application/json', 'Accept-Encoding': 'identity', 'User-Agent': 'UTRONIXPULSE/1.0'}
        if TONCENTER_API_KEY:
            headers['X-API-Key'] = TONCENTER_API_KEY
        req = urllib.request.Request(f'{TONCENTER_URL}/getTransactions?{query}', headers=headers)
        with urllib.request.urlopen(req, timeout=20) as response:
            raw = response.read()
            charset = response.headers.get_content_charset() or 'utf-8'
            body = raw.decode(charset, errors='replace')
            return json.loads(body)
    data = await asyncio.to_thread(request)
    return data.get('result', []) if data.get('ok') else []

async def payment_watcher():
    while True:
        try:
            invoices = await db.pending_invoices()
            if invoices:
                txs = await ton_transactions()
                for invoice in invoices:
                    for tx in txs:
                        msg = tx.get('in_msg') or {}
                        comment = extract_ton_comment(msg)
                        if comment != invoice['invoice_code']: continue
                        destination = msg.get('destination') or ''
                        value = int(msg.get('value') or 0)
                        txid = tx.get('transaction_id') or {}
                        tx_hash = str(txid.get('hash') or tx.get('hash') or '')
                        tx_lt = str(txid.get('lt') or tx.get('lt') or '')
                        if ton_destination_matches(destination) and value == invoice['amount_nano'] and tx_hash:
                            if await db.mark_invoice_paid(invoice['id'], tx_hash, tx_lt):
                                await db.log_event(None, 'ton_payment_confirmed', 'invoice', str(invoice['id']), {'user_id': invoice['user_id'], 'tx_hash': tx_hash})
                                try: await bot.send_message(invoice['user_id'], '<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Оплата подтверждена в TON. Пожизненный доступ активирован. Отправьте /start.')
                                except Exception: log.exception('paid notification failed')
                        if ton_destination_matches(destination) and value == invoice['amount_nano'] and tx_hash:
                            break
        except Exception: log.exception('TON watcher error')
        await asyncio.sleep(20)

async def persistent_kb(user_id: int):
    # Только четыре основных раздела остаются в нижней панели Telegram.
    rows = [
        [KeyboardButton(text='✉️ Новая рассылка'), KeyboardButton(text='⏱ Мои рассылки')],
        [KeyboardButton(text='📡 Каналы'), KeyboardButton(text='👤 Профиль')],
        [KeyboardButton(text='🛡 SCAM BASE'), KeyboardButton(text='🤝 Сделки')]
    ]
    return ReplyKeyboardMarkup(
        keyboard=rows,
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder='Выберите основной раздел'
    )


async def main_kb(user_id: int | None = None):
    rows = [
        [InlineKeyboardButton(text='📡 Доступные каналы и статусы', callback_data='channels')],
        [InlineKeyboardButton(text='✉️ Новая рассылка', callback_data='newcamp'), InlineKeyboardButton(text='⏱ Мои рассылки', callback_data='campaigns')],
        [InlineKeyboardButton(text='👤 Мой профиль', callback_data='profile'), InlineKeyboardButton(text='🛡 SCAM BASE', callback_data='scaminfo')],
        [InlineKeyboardButton(text='🤝 Сделки', callback_data='deals:home')],
        [InlineKeyboardButton(text='ℹ️ Помощь', callback_data='help')],
        [InlineKeyboardButton(text='🧩 Шаблоны', callback_data='templates'), InlineKeyboardButton(text='📥 Экспорт Excel', callback_data='export_xlsx')]
    ]
    if user_id is not None and await db.is_admin(user_id):
        rows.insert(0, [InlineKeyboardButton(text='➕ Подключить канал', callback_data='addch')])
        rows.append([InlineKeyboardButton(text='👥 Управление доступом', callback_data='access_list')])
        rows.append([InlineKeyboardButton(text='📊 Общая статистика', callback_data='stats')])
        rows.append([InlineKeyboardButton(text='🧾 Журнал действий', callback_data='audit')])
    return InlineKeyboardMarkup(inline_keyboard=rows)

@dp.message(CommandStart())
async def start(m: Message, state: FSMContext):
    if not await guard(m): return
    await state.clear()
    await m.answer('<tg-emoji emoji-id="6210520695676346836">✈️</tg-emoji> <b>UTRONIX PULSE</b>\n\nДобро пожаловать! Главные разделы теперь всегда доступны в нижней панели Telegram. Нажмите нужную кнопку, чтобы открыть раздел.\n\n<tg-emoji emoji-id="6210520695676346836">✈️</tg-emoji> Управление публикациями во всех подключённых Telegram-каналах.\n<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> Чтобы подключить канал, добавьте бота в администраторы с правом публикации.', reply_markup=await persistent_kb(m.from_user.id))
    await m.answer('Откройте нужный раздел:', reply_markup=await main_kb(m.from_user.id))

@dp.callback_query(F.data == 'pay_access')
async def pay_access(c: CallbackQuery):
    await db.register_user(c.from_user.id, c.from_user.username, c.from_user.first_name)
    price = await db.setting('access_price_ton', '0')
    if float(price or 0) <= 0: await c.answer('Цена доступа ещё не установлена', show_alert=True); return
    code = 'BOB-' + str(c.from_user.id) + '-' + secrets.token_hex(6).upper()
    amount = ton_nano(price)
    await db.create_invoice(c.from_user.id, amount, code)
    url = 'https://app.tonkeeper.com/transfer/' + TON_WALLET + '?' + urllib.parse.urlencode({'amount': str(amount), 'text': code})
    await c.message.answer(f'<tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> <b>Счёт создан</b>\nСумма: {price} <tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> TON\nКомментарий обязателен: <code>{code}</code>', reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Открыть Tonkeeper', url=url)], [InlineKeyboardButton(text='Проверить оплату', callback_data='check_payment')]]))
    await c.answer()

@dp.callback_query(F.data == 'check_payment')
async def check_payment(c: CallbackQuery):
    if await db.has_access(c.from_user.id): await c.answer('Доступ уже активирован'); return
    await c.answer('Ожидаю подтверждение транзакции в блокчейне TON.', show_alert=True)

@dp.message(Command('setprice'))
async def setprice(m: Message):
    if not await db.is_admin(m.from_user.id): return
    try: price = float(m.text.split(maxsplit=1)[1].replace(',', '.'))
    except Exception: await m.answer('Формат: /setprice 1.5'); return
    if not 0 < price <= 100000: await m.answer('Цена должна быть больше 0 TON.'); return
    await db.set_setting('access_price_ton', str(price))
    await m.answer(f'Цена пожизненного доступа: {price:g} <tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> TON.')

async def find_user_by_username(username: str):
    username = (username or '').strip().lstrip('@').lower()
    if not username:
        return None
    async with db.pool.acquire() as conn:
        return await conn.fetchrow(
            'SELECT user_id, username, first_name FROM users WHERE lower(username)=$1 ORDER BY created_at DESC LIMIT 1',
            username
        )

@dp.message(Command('grant'))
async def grant(m: Message):
    if not await db.is_admin(m.from_user.id): return
    parts = (m.text or '').split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().startswith('@'):
        await m.answer('Формат: /grant @username')
        return
    user = await find_user_by_username(parts[1])
    if not user:
        await m.answer('Пользователь не найден. Он должен хотя бы один раз запустить бота через /start.')
        return
    await db.set_access(user['user_id'], True)
    await db.log_event(m.from_user.id, 'access_granted', 'user', str(user['user_id']), {'username': user['username']})
    try:
        await bot.send_message(user['user_id'], '<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Администратор выдал вам пожизненный доступ. Отправьте /start, чтобы открыть меню.')
    except Exception:
        log.info('Could not notify granted user %s', user['user_id'])
    await m.answer(f'<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Пожизненный доступ выдан @{user["username"]}.')

@dp.message(Command('revoke'))
async def revoke(m: Message):
    if not await db.is_admin(m.from_user.id): return
    parts = (m.text or '').split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().startswith('@'):
        await m.answer('Формат: /revoke @username')
        return
    user = await find_user_by_username(parts[1])
    if not user:
        await m.answer('Пользователь не найден. Он должен хотя бы один раз запустить бота через /start.')
        return
    await db.set_access(user['user_id'], False)
    await db.log_event(m.from_user.id, 'access_revoked', 'user', str(user['user_id']), {'username': user['username']})
    try:
        await bot.send_message(user['user_id'], '<tg-emoji emoji-id="5258382581375723416">❗️</tg-emoji> Ваш пожизненный доступ отозван администратором. Активные рассылки остановлены.')
    except Exception:
        log.info('Could not notify revoked user %s', user['user_id'])
    await m.answer(f'<tg-emoji emoji-id="5258382581375723416">❗️</tg-emoji> Доступ отозван у @{user["username"]}. Активные рассылки пользователя остановлены.')

@dp.message(Command('help'))
async def help_cmd(m: Message):
    if not await guard(m): return
    await m.answer('<tg-emoji emoji-id="6210520695676346836">✈️</tg-emoji> <b>Помощь UTRONIX PULSE</b>\\n\\n/start — открыть главное меню\\nсделка @username — создать TON-сделку\\n/dealcommission 3 — комиссия в процентах (администратор)\\n/dealwallet UQ... — ваш кошелёк для выплат\\n/dealadmin — споры и ожидающие выплаты\\n/cancel — отменить действие\\n\\n<b>🛡 Модерация групп</b> (команды вводятся обычным текстом в группе):\\nБан @username причина\\nРазбан @username\\nМут @username 10м причина\\nРазмут @username\\nКик @username\\nВарн @username причина\\nСнять варн @username\\nМодерация включить / выключить\\nАнтиссылки включить / выключить\\nАнтифлуд включить / выключить\\nКапча включить / выключить\\nГлобан @username причина — блокировка во всех группах, где бот администратор\\nСнять глобан @username — отмена глобальной блокировки\\nЕсли бот не знает пользователя по @username, ответьте командой на его сообщение или укажите Telegram ID.\\n\\n<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> Для модерации добавьте бота в администраторы с правами блокировки, ограничения и удаления сообщений. Рассылки отправляются только в подключённые каналы, с разрешения их владельцев.')

@dp.message(Command('cancel'))
async def cancel(m: Message, state: FSMContext):
    if not await guard(m): return
    await state.clear(); await m.answer('Действие отменено.', reply_markup=await main_kb(m.from_user.id))


@dp.callback_query(F.data == 'profile')
async def profile(c: CallbackQuery):
    # Сразу закрываем Telegram callback, чтобы кнопка не зависала при запросе к БД.
    await c.answer()
    uid = c.from_user.id
    try:
        await db.register_user(uid, c.from_user.username, c.from_user.first_name)
        admin = await db.is_admin(uid)
        async with db.pool.acquire() as conn:
            user = await conn.fetchrow(
                "SELECT username, first_name, access_granted, created_at FROM users WHERE user_id=$1", uid
            )
            totals = await conn.fetchrow("""
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE status='active') AS active,
                       count(*) FILTER (WHERE status='paused') AS paused,
                       count(*) FILTER (WHERE status='completed') AS completed
                FROM campaigns WHERE owner_user_id=$1
            """, uid)
            deliveries = await conn.fetchrow("""
                SELECT count(*) FILTER (WHERE d.status='sent') AS sent,
                       count(*) FILTER (WHERE d.status='failed') AS failed
                FROM deliveries d JOIN campaigns ca ON ca.id=d.campaign_id
                WHERE ca.owner_user_id=$1
            """, uid)

        label = ("@" + user["username"]) if user["username"] else (user["first_name"] or c.from_user.first_name or "Пользователь")
        access = "Администратор" if admin else ("Пожизненный доступ активен" if user["access_granted"] else "Доступ не приобретён")
        created = user["created_at"].strftime("%d.%m.%Y") if user["created_at"] else "—"
        caption = (
            f'<b>👤 UTRONIX ID</b>  <code>#{uid}</code>\n'
            f'<b>{html.escape(label)}</b>\n'
            f'<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> Доступ: <b>{html.escape(access)}</b>\n'
            f'<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> В системе с: <b>{created}</b>\n\n'
            f'<b>📨 МОИ РАССЫЛКИ</b>\n'
            f'Всего: <b>{totals["total"]}</b>  ·  Активные: <b>{totals["active"]}</b>\n'
            f'На паузе: <b>{totals["paused"]}</b>  ·  Завершены: <b>{totals["completed"]}</b>\n\n'
            f'<b>📊 ПУБЛИКАЦИИ</b>\n'
            f'<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Успешно: <b>{deliveries["sent"]}</b>\n'
            f'<tg-emoji emoji-id="5258382581375723416">❗️</tg-emoji> С ошибками: <b>{deliveries["failed"]}</b>'
        )
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🟢 Мои рассылки", callback_data="campaigns"),
             InlineKeyboardButton(text="🔵 Мои каналы", callback_data="channels")],
            [InlineKeyboardButton(text="🟣 Мои шаблоны", callback_data="templates"),
             InlineKeyboardButton(text="🟢 Экспорт Excel", callback_data="export_xlsx")],
            [InlineKeyboardButton(text="⚪ Главное меню", callback_data="home")]
        ])
        try:
            photos = await bot.get_user_profile_photos(uid, limit=1)
            if photos.total_count and photos.photos:
                await c.message.answer_photo(photos.photos[0][-1].file_id, caption=caption, reply_markup=keyboard)
            else:
                await c.message.answer(caption, reply_markup=keyboard)
        except Exception:
            log.exception("Could not load profile avatar for user_id=%s", uid)
            await c.message.answer(caption, reply_markup=keyboard)
    except Exception:
        log.exception("Failed to load profile for user_id=%s", uid)
        await c.message.answer("Не удалось загрузить профиль из-за ошибки базы данных. Ошибка записана в журнал бота; администратор сможет проверить её по логам.")

@dp.callback_query(F.data == 'home')
async def home(c: CallbackQuery):
    await c.message.answer('<b>UTRONIX PULSE</b>\nГлавное меню:', reply_markup=await main_kb(c.from_user.id))
    await c.answer()

@dp.callback_query(F.data == 'help')
async def cb_help(c: CallbackQuery):
    await c.message.answer('<tg-emoji emoji-id="6210520695676346836">✈️</tg-emoji> <b>Как начать</b>\n\n<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> 1. Добавьте бота администратором в нужный канал.\n2. Подключите канал через меню.\n3. Создайте рассылку и выберите площадки для публикации.\n\nСообщения копируются без отметки «переслано».')
    await c.answer()

@dp.callback_query(F.data == 'addch')
async def addch(c: CallbackQuery, state: FSMContext):
    if not await db.is_admin(c.from_user.id): return await c.answer('Нет доступа', show_alert=True)
    await state.set_state(Flow.add_channel)
    await c.message.answer('<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> Отправьте @username или числовой ID канала.\n\n<tg-emoji emoji-id="6208637408351625817">💼</tg-emoji> Сначала добавьте меня в канал администратором с правом публикации.')
    await c.answer()

@dp.message(Flow.add_channel)
async def addch_input(m: Message, state: FSMContext):
    if not await guard(m): return
    target = (m.text or '').strip()
    if not target: return await m.answer('Нужен @username или числовой ID.')
    try:
        chat = await bot.get_chat(int(target) if target.lstrip('-').isdigit() else target)
        me = await bot.get_me()
        member = await bot.get_chat_member(chat.id, me.id)
        if member.status not in ('administrator', 'creator'):
            return await m.answer('Бот должен быть администратором канала или группы.')
        if chat.type == 'channel' and member.status == 'administrator' and not getattr(member, 'can_post_messages', False):
            return await m.answer('В канале выдайте боту право «Публикация сообщений».')
        if chat.type not in ('channel', 'group', 'supergroup'):
            return await m.answer('Поддерживаются только каналы, группы и супергруппы.')
        async with db.pool.acquire() as conn:
            await conn.execute('INSERT INTO channels(chat_id,title,username,added_by,active) VALUES($1,$2,$3,$4,TRUE) ON CONFLICT(chat_id) DO UPDATE SET title=EXCLUDED.title, username=EXCLUDED.username, active=TRUE', chat.id, chat.title or str(chat.id), chat.username, m.from_user.id)
        await db.log_event(m.from_user.id, 'channel_connected', 'channel', str(chat.id), {'title': chat.title or str(chat.id)})
        await state.clear(); await m.answer(f'Канал <b>{html.escape(chat.title or str(chat.id))}</b> подключён.', reply_markup=await main_kb(m.from_user.id))
    except Exception as e:
        log.exception('channel add failed')
        await m.answer(f'Не удалось подключить канал: {str(e)[:250]}')

@dp.callback_query(F.data == 'channels')
async def channels(c: CallbackQuery):
    async with db.pool.acquire() as conn: rows = await conn.fetch('SELECT chat_id,title,username FROM channels WHERE active=TRUE ORDER BY title')
    if not rows:
        text = 'Пока нет подключённых каналов.'
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ])
    else:
        text = '<tg-emoji emoji-id="6208637408351625817">🇸🇻</tg-emoji> <b>Подключённые каналы</b>\n' + '\n'.join(
            f'• {html.escape(r["title"])} ({html.escape("@"+r["username"] if r["username"] else str(r["chat_id"]))})'
            for r in rows
        )
        keyboard = None
        if await db.is_admin(c.from_user.id):
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                *[[InlineKeyboardButton(text="➖ Отключить " + r["title"][:32], callback_data=f'channeloff:{r["chat_id"]}')] for r in rows],
                [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
            ])
        else:
            keyboard = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
            ])
    await c.message.answer(text, reply_markup=keyboard)
    await c.answer()

@dp.callback_query(F.data.startswith('channeloff:'))
async def channel_off(c: CallbackQuery):
    if not await db.is_admin(c.from_user.id):
        return await c.answer('Нет доступа', show_alert=True)
    try:
        chat_id = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный канал', show_alert=True)
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT title FROM channels WHERE chat_id=$1 AND active=TRUE", chat_id)
        if not row:
            return await c.answer('Канал уже отключён или не найден', show_alert=True)
        await conn.execute("UPDATE channels SET active=FALSE WHERE chat_id=$1", chat_id)
    await db.log_event(c.from_user.id, 'channel_deactivated', 'channel', str(chat_id), {'title': row['title']})
    await c.message.answer(f'Канал <b>{html.escape(row["title"])}</b> отключён. Новые публикации в него отправляться не будут.')
    await c.answer('Канал отключён')


@dp.callback_query(F.data == 'newcamp')
async def newcamp(c: CallbackQuery, state: FSMContext):
    if not await db.has_access(c.from_user.id):
        price = await db.setting('access_price_ton', '0')
        if float(price or 0) <= 0:
            await c.message.answer('Создание рассылок платное. Администратор ещё не установил цену доступа.')
        else:
            await c.message.answer(f'<tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> <b>Для создания рассылок нужен пожизненный доступ.</b>\nЦена: <b>{price} <tg-emoji emoji-id="5307554373457440075">💎</tg-emoji> TON</b>.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='💎 Оплатить TON', callback_data='pay_access')]]))
        return await c.answer()
    async with db.pool.acquire() as conn: n = await conn.fetchval('SELECT count(*) FROM channels WHERE active=TRUE')
    if not n: await c.answer('Сначала подключите хотя бы один канал.', show_alert=True); return
    await state.set_state(Flow.campaign_content)
    prompt = await c.message.answer('<tg-emoji emoji-id="5296541196842200155">🖼</tg-emoji> Отправьте сообщение для публикации: текст, фото, видео, GIF или документ. Я скопирую его в выбранные каналы без отметки «переслано».')
    await state.update_data(bot_prompt_message_id=prompt.message_id)
    await c.answer()

@dp.message(Flow.campaign_content)
async def campaign_content(m: Message, state: FSMContext):
    if not await guard(m): return
    if m.content_type not in ('text','photo','video','animation','document','audio','voice','video_note','sticker'):
        return await m.answer('Этот тип сообщения не поддерживается. Отправьте текст, фото, видео, GIF, документ, аудио или стикер.')
    await state.update_data(source_chat_id=m.chat.id, source_message_id=m.message_id)
    await state.set_state(Flow.campaign_title)
    await ask_next(m, state, 'Введите название кампании (например, «Акция декабря»).')

@dp.message(Flow.campaign_title)
async def campaign_title(m: Message, state: FSMContext):
    if not await guard(m): return
    title=(m.text or '').strip()[:100]
    if not title: return await m.answer('Введите название текстом.')
    await state.update_data(title=title); await state.set_state(Flow.campaign_repeats)
    await ask_next(m, state, f'Сколько повторений в час? Введите число от 1 до {MAX_REPEATS}. Например: 4.')

@dp.message(Flow.campaign_repeats)
async def campaign_repeats(m: Message, state: FSMContext):
    if not await guard(m): return
    try: n=int(m.text)
    except: return await m.answer('Введите целое число.')
    if not 1 <= n <= MAX_REPEATS: return await m.answer(f'Допустимо от 1 до {MAX_REPEATS}.')
    await state.update_data(repeats=n); await state.set_state(Flow.campaign_days)
    await ask_next(m, state, f'Сколько дней должна работать авторассылка? От 1 до {MAX_DAYS}.')

@dp.message(Flow.campaign_days)
async def campaign_days(m: Message, state: FSMContext):
    if not await guard(m): return
    try: days=int(m.text)
    except: return await m.answer('Введите целое число.')
    if not 1 <= days <= MAX_DAYS: return await m.answer(f'Допустимо от 1 до {MAX_DAYS} дней.')
    await state.update_data(days=days)
    await state.set_state(Flow.campaign_schedule)
    await ask_next(m, state, 'Когда начать рассылку? Напишите «сейчас» или дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ (по московскому времени (МСК, UTC+3)).')


@dp.message(Flow.campaign_schedule)
async def campaign_schedule(m: Message, state: FSMContext):
    if not await guard(m): return
    raw = (m.text or '').strip().lower()
    if raw in ('сейчас', 'сразу', 'now'):
        start_at = datetime.now(timezone.utc)
    else:
        try:
            local_dt = datetime.strptime(raw, '%d.%m.%Y %H:%M').replace(tzinfo=TZ)
            start_at = local_dt.astimezone(timezone.utc)
            if start_at <= datetime.now(timezone.utc):
                return await m.answer('Укажите время в будущем или напишите «сейчас».')
        except ValueError:
            return await m.answer('Формат: ДД.ММ.ГГГГ ЧЧ:ММ, например 27.12.2026 18:30. Или «сейчас».')
    await state.update_data(start_at=start_at.isoformat())
    async with db.pool.acquire() as conn:
        channels = await conn.fetch('SELECT chat_id,title FROM channels WHERE active=TRUE ORDER BY title')
    buttons = [[InlineKeyboardButton(text='📣 Все каналы', callback_data='target:all')]]
    buttons += [[InlineKeyboardButton(text=r['title'][:45], callback_data=f'target:{r["chat_id"]}')] for r in channels]
    buttons += [[InlineKeyboardButton(text='Отмена', callback_data='target:cancel')]]
    await state.set_state(Flow.campaign_targets)
    await ask_next(m, state, 'Выберите каналы для публикации:', reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.callback_query(Flow.campaign_targets, F.data.startswith('target:'))
async def campaign_target(c: CallbackQuery, state: FSMContext):
    if not await db.has_access(c.from_user.id): return await c.answer('Нет доступа', show_alert=True)
    val=c.data.split(':',1)[1]
    if val=='cancel': await state.clear(); await c.message.answer('Создание отменено.', reply_to_message_id=c.message.message_id, reply_markup=await main_kb(c.from_user.id)); return await c.answer()
    data=await state.get_data()
    async with db.pool.acquire() as conn:
        if val=='all':
            ids=[r['chat_id'] for r in await conn.fetch('SELECT chat_id FROM channels WHERE active=TRUE')]
        else:
            try:
                requested_id = int(val)
            except ValueError:
                return await c.answer('Некорректный канал', show_alert=True)
            valid_id = await conn.fetchval('SELECT chat_id FROM channels WHERE active=TRUE AND chat_id=$1', requested_id)
            if not valid_id:
                return await c.answer('Этот канал недоступен или отключён', show_alert=True)
            ids=[valid_id]
        if not ids: await c.answer('Нет активных каналов', show_alert=True); return
        now=datetime.now(timezone.utc); start_at=datetime.fromisoformat(data.get('start_at') or now.isoformat()); ends=start_at+timedelta(days=data['days']); interval=max(60,3600//data['repeats'])
        cid=await conn.fetchval('''INSERT INTO campaigns(title,source_chat_id,source_message_id,created_by,owner_user_id,status,repeats_per_hour,duration_days,interval_seconds,next_run_at,ends_at)
          VALUES($1,$2,$3,$4,$4,'active',$5,$6,$7,$8,$9) RETURNING id''',data['title'],data['source_chat_id'],data['source_message_id'],c.from_user.id,data['repeats'],data['days'],interval,start_at,ends)
        await conn.executemany('INSERT INTO campaign_channels(campaign_id,chat_id) VALUES($1,$2) ON CONFLICT DO NOTHING',[(cid,x) for x in ids])
    await state.clear()
    await db.log_event(c.from_user.id, 'campaign_created', 'campaign', str(cid), {'title': data['title'], 'channels': len(ids), 'repeats_per_hour': data['repeats'], 'duration_days': data['days'], 'start_at': start_at.isoformat()})
    await c.message.answer(f'<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> Кампания <b>#{cid} {html.escape(data["title"])}</b> запущена.\nКаналов: {len(ids)}\nПовторений в час: {data["repeats"]}\nСрок: {data["days"]} дн.\nСтарт: {start_at.astimezone(TZ).strftime("%d.%m.%Y %H:%M")} ({TZ.key})\nИнтервал: примерно {interval//60} мин.', reply_to_message_id=c.message.message_id, reply_markup=await main_kb(c.from_user.id))
    await c.answer('Кампания создана')

@dp.callback_query(F.data == 'campaigns')
async def campaigns(c: CallbackQuery):
    admin = await db.is_admin(c.from_user.id)
    async with db.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT ca.id, ca.title, ca.status, ca.repeats_per_hour, ca.duration_days,
                   ca.interval_seconds, ca.created_at, ca.ends_at, ca.next_run_at, ca.last_run_at,
                   ca.owner_user_id, u.username AS owner_username, u.first_name AS owner_first_name,
                   ARRAY(SELECT ch.title
                         FROM campaign_channels cc
                         JOIN channels ch USING(chat_id)
                         WHERE cc.campaign_id=ca.id
                         ORDER BY ch.title) AS channel_titles,
                   (SELECT count(*) FROM campaign_channels cc
                    WHERE cc.campaign_id=ca.id) AS channel_count,
                   (SELECT count(*) FROM deliveries d
                    WHERE d.campaign_id=ca.id AND d.status='sent') AS sent_count,
                   (SELECT count(*) FROM deliveries d
                    WHERE d.campaign_id=ca.id AND d.status='failed') AS failed_count
            FROM campaigns ca
            LEFT JOIN users u ON u.user_id=ca.owner_user_id
            WHERE ca.status <> 'completed'
              AND ($1::boolean OR ca.owner_user_id=$2)
            ORDER BY ca.id DESC LIMIT 20
        """, admin, c.from_user.id)

    if not rows:
        await c.message.answer('Пока нет созданных рассылок.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ]))
        return await c.answer()

    status_labels = {
        'active': '🟢 Активна',
        'paused': '⏸ На паузе',
        'completed': '🏁 Завершена',
        'draft': '📝 Черновик',
    }

    def fmt_dt(value):
        return value.astimezone(TZ).strftime('%d.%m.%Y %H:%M МСК') if value else '—'

    for r in rows:
        channels = r['channel_titles'] or []
        channels_text = '\n'.join(f'  • {html.escape(name)}' for name in channels) if channels else '  • Каналы не указаны'
        interval_minutes = max(1, round(r['interval_seconds'] / 60))
        owner_line = ''
        if admin:
            owner_name = ('@' + r['owner_username']) if r['owner_username'] else (r['owner_first_name'] or str(r['owner_user_id']))
            owner_line = f'\nВладелец: {html.escape(owner_name)}'
        text = (
            f'<b>📣 Рассылка #{r["id"]} — {html.escape(r["title"])}</b>\n'
            f'Статус: {status_labels.get(r["status"], html.escape(r["status"]))}'
            f'{owner_line}\n\n'
            f'<b>Расписание</b>\n'
            f'• Частота: {r["repeats_per_hour"]} раз/час\n'
            f'• Интервал: примерно {interval_minutes} мин.\n'
            f'• Продолжительность: {r["duration_days"]} дн.\n'
            f'• Создана: {fmt_dt(r["created_at"])}\n'
            f'• Завершение по сроку: {fmt_dt(r["ends_at"])}\n'
            f'• Следующая публикация: {fmt_dt(r["next_run_at"])}\n'
            f'• Последний запуск: {fmt_dt(r["last_run_at"])}\n\n'
            f'<b>Каналы ({r["channel_count"]})</b>\n{channels_text}\n\n'
            f'<b>Результаты</b>\n'
            f'• Успешно отправлено: {r["sent_count"]}\n'
            f'• Ошибок отправки: {r["failed_count"]}'
        )
        control_rows = []
        if r['status'] in ('active', 'paused'):
            control_rows.append([
                InlineKeyboardButton(text='⏸ Пауза' if r['status']=='active' else '▶️ Возобновить', callback_data=f'toggle:{r["id"]}'),
                InlineKeyboardButton(text='🗑 Завершить', callback_data=f'stop:{r["id"]}')
            ])
            control_rows.append([
                InlineKeyboardButton(text='✏️ Изменить частоту и срок', callback_data=f'edit:{r["id"]}'),
                InlineKeyboardButton(text='🧩 Сохранить шаблон', callback_data=f'templatesave:{r["id"]}')
            ])
        else:
            control_rows.append([InlineKeyboardButton(text='🧩 Сохранить шаблон', callback_data=f'templatesave:{r["id"]}')])
        if r['failed_count'] > 0:
            control_rows.append([InlineKeyboardButton(text=f'🔁 Повторить ошибки ({r["failed_count"]})', callback_data=f'retry:{r["id"]}')])
        kb = InlineKeyboardMarkup(inline_keyboard=control_rows) if control_rows else None
        await c.message.answer(text, reply_markup=kb)
    await c.answer()

@dp.callback_query(F.data.startswith('toggle:'))
async def toggle(c: CallbackQuery):
    cid=int(c.data.split(':')[1])
    async with db.pool.acquire() as conn:
        status=await conn.fetchval('SELECT status FROM campaigns WHERE id=$1 AND ($2::boolean OR owner_user_id=$3)',cid,await db.is_admin(c.from_user.id),c.from_user.id)
        if status is None:
            return await c.answer('Рассылка не найдена или у вас нет доступа', show_alert=True)
        if status=='active':
            await conn.execute("UPDATE campaigns SET status='paused' WHERE id=$1",cid)
        elif status=='paused':
            await conn.execute("UPDATE campaigns SET status='active',next_run_at=now() WHERE id=$1",cid)
        else:
            return await c.answer('Кампания уже завершена',show_alert=True)
    await db.log_event(c.from_user.id, 'campaign_status_changed', 'campaign', str(cid), {'status': 'paused' if status == 'active' else 'active'})
    await c.answer('Статус изменён'); await c.message.edit_reply_markup(reply_markup=None)

@dp.callback_query(F.data.startswith('stop:'))
async def stop(c: CallbackQuery):
    cid=int(c.data.split(':')[1])
    async with db.pool.acquire() as conn:
        result = await conn.execute("UPDATE campaigns SET status='completed' WHERE id=$1 AND status IN ('active','paused') AND ($2::boolean OR owner_user_id=$3)",cid,await db.is_admin(c.from_user.id),c.from_user.id)
    if not result.endswith('1'):
        return await c.answer('Рассылка не найдена, уже завершена или у вас нет доступа', show_alert=True)
    await db.log_event(c.from_user.id, 'campaign_completed', 'campaign', str(cid))
    await c.answer('Кампания завершена')
    await c.message.edit_reply_markup(reply_markup=None)


@dp.callback_query(F.data == 'templates')
async def templates(c: CallbackQuery):
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id,title,created_at FROM campaign_templates WHERE owner_user_id=$1 ORDER BY id DESC LIMIT 20",
            c.from_user.id
        )
    if not rows:
        await c.message.answer('Пока нет шаблонов. Откройте карточку своей рассылки и нажмите «Сохранить шаблон».',
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
            ]))
    else:
        buttons = []
        for row in rows:
            buttons.append([InlineKeyboardButton(
                text=f'🧩 {row["title"][:45]}',
                callback_data=f'templateuse:{row["id"]}'
            ), InlineKeyboardButton(text='✖', callback_data=f'templatedel:{row["id"]}')])
        buttons.append([InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')])
        await c.message.answer('<b>Мои шаблоны</b>\nВыберите шаблон, чтобы создать новую рассылку с тем же исходным сообщением.', reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await c.answer()

@dp.callback_query(F.data.startswith('templatesave:'))
async def template_save(c: CallbackQuery):
    try:
        cid = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный ID', show_alert=True)
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT title,source_chat_id,source_message_id FROM campaigns WHERE id=$1 AND ($2::boolean OR owner_user_id=$3)",
            cid, await db.is_admin(c.from_user.id), c.from_user.id
        )
    if not row:
        return await c.answer('Рассылка не найдена или нет доступа', show_alert=True)
    tid = await db.save_template(c.from_user.id, row['title'], row['source_chat_id'], row['source_message_id'])
    await db.log_event(c.from_user.id, 'template_saved', 'template', str(tid), {'title': row['title']})
    await c.answer('Шаблон сохранён')
    await c.message.answer(f'🧩 Шаблон «{html.escape(row["title"])}» сохранён. Найти его можно в разделе «Шаблоны».')

@dp.callback_query(F.data.startswith('templateuse:'))
async def template_use(c: CallbackQuery, state: FSMContext):
    if not await db.has_access(c.from_user.id):
        return await c.answer('Для создания рассылок нужен доступ', show_alert=True)
    try:
        tid = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный шаблон', show_alert=True)
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM campaign_templates WHERE id=$1 AND owner_user_id=$2", tid, c.from_user.id)
    if not row:
        return await c.answer('Шаблон не найден', show_alert=True)
    await state.clear()
    await state.update_data(source_chat_id=row['source_chat_id'], source_message_id=row['source_message_id'])
    await state.set_state(Flow.campaign_title)
    await c.message.answer(f'Используется шаблон «{html.escape(row["title"])}». Введите название новой рассылки:')
    await c.answer('Шаблон загружен')

@dp.callback_query(F.data.startswith('templatedel:'))
async def template_delete(c: CallbackQuery):
    try:
        tid = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный шаблон', show_alert=True)
    async with db.pool.acquire() as conn:
        result = await conn.execute("DELETE FROM campaign_templates WHERE id=$1 AND owner_user_id=$2", tid, c.from_user.id)
    if not result.endswith('1'):
        return await c.answer('Шаблон не найден', show_alert=True)
    await db.log_event(c.from_user.id, 'template_deleted', 'template', str(tid))
    await c.answer('Шаблон удалён')
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id,title FROM campaign_templates WHERE owner_user_id=$1 ORDER BY id DESC LIMIT 20",
            c.from_user.id
        )
    if rows:
        buttons = [
            [InlineKeyboardButton(text=f'🧩 {row["title"][:45]}', callback_data=f'templateuse:{row["id"]}'),
             InlineKeyboardButton(text='✖', callback_data=f'templatedel:{row["id"]}')]
            for row in rows
        ]
        buttons.append([InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')])
        await c.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    else:
        await c.message.edit_text('Шаблон удалён. Сохранённых шаблонов больше нет.',
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
            ]))

@dp.callback_query(F.data.startswith('edit:'))
async def campaign_edit(c: CallbackQuery, state: FSMContext):
    try:
        cid = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный ID', show_alert=True)
    async with db.pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id FROM campaigns WHERE id=$1 AND status IN ('active','paused') AND ($2::boolean OR owner_user_id=$3)", cid, await db.is_admin(c.from_user.id), c.from_user.id)
    if not row:
        return await c.answer('Рассылка не найдена или недоступна для изменения', show_alert=True)
    await state.clear()
    await state.update_data(edit_campaign_id=cid)
    await state.set_state(Flow.edit_repeats)
    await c.message.answer(f'Изменение рассылки #{cid}\nВведите новую частоту публикаций в час (1–{MAX_REPEATS}):')
    await c.answer()

@dp.message(Flow.edit_repeats)
async def edit_repeats_input(m: Message, state: FSMContext):
    if not await guard(m): return
    try:
        repeats = int((m.text or '').strip())
    except ValueError:
        return await m.answer('Введите целое число.')
    if not 1 <= repeats <= MAX_REPEATS:
        return await m.answer(f'Допустимо от 1 до {MAX_REPEATS}.')
    await state.update_data(edit_repeats=repeats)
    await state.set_state(Flow.edit_days)
    await m.answer(f'Введите новый срок работы в днях (1–{MAX_DAYS}):')

@dp.message(Flow.edit_days)
async def edit_days_input(m: Message, state: FSMContext):
    if not await guard(m): return
    try:
        days = int((m.text or '').strip())
    except ValueError:
        return await m.answer('Введите целое число.')
    if not 1 <= days <= MAX_DAYS:
        return await m.answer(f'Допустимо от 1 до {MAX_DAYS}.')
    data = await state.get_data()
    cid = data['edit_campaign_id']
    async with db.pool.acquire() as conn:
        result = await conn.execute(
            "UPDATE campaigns SET repeats_per_hour=$3, interval_seconds=$4, duration_days=$5, ends_at=now()+($6 * interval '1 day') WHERE id=$1 AND status IN ('active','paused') AND ($2::boolean OR owner_user_id=$7)",
            cid, await db.is_admin(m.from_user.id), data['edit_repeats'], max(60, 3600 // data['edit_repeats']), days, days, m.from_user.id
        )
    await state.clear()
    if not result.endswith('1'):
        return await m.answer('Не удалось изменить рассылку: она завершена или недоступна.')
    await db.log_event(m.from_user.id, 'campaign_edited', 'campaign', str(cid), {'repeats_per_hour': data['edit_repeats'], 'duration_days': days})
    await m.answer(f'Настройки рассылки #{cid} обновлены.\nЧастота: {data["edit_repeats"]} раз/час\nСрок от текущего момента: {days} дн.', reply_markup=await main_kb(m.from_user.id))

@dp.callback_query(F.data == 'export_xlsx')
async def export_xlsx(c: CallbackQuery):
    admin = await db.is_admin(c.from_user.id)
    async with db.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT ca.id, ca.title, ca.status, ca.repeats_per_hour, ca.duration_days,
                   ca.created_at, ca.next_run_at, ca.ends_at, ca.owner_user_id,
                   u.username, u.first_name,
                   (SELECT count(*) FROM deliveries d WHERE d.campaign_id=ca.id AND d.status='sent') AS sent,
                   (SELECT count(*) FROM deliveries d WHERE d.campaign_id=ca.id AND d.status='failed') AS failed
            FROM campaigns ca LEFT JOIN users u ON u.user_id=ca.owner_user_id
            WHERE ($1::boolean OR ca.owner_user_id=$2) ORDER BY ca.id DESC
        """, admin, c.from_user.id)
    wb = Workbook()
    ws = wb.active
    ws.title = 'Рассылки'
    ws.append(['ID', 'Название', 'Статус', 'Владелец', 'Частота/час', 'Срок, дни', 'Создана (МСК)', 'Следующий запуск (МСК)', 'Окончание (МСК)', 'Успешно', 'Ошибки'])
    for row in rows:
        owner = ('@' + row['username']) if row['username'] else (row['first_name'] or str(row['owner_user_id']))
        ws.append([row['id'], row['title'], row['status'], owner, row['repeats_per_hour'], row['duration_days'],
                   row['created_at'].isoformat() if row['created_at'] else '',
                   row['next_run_at'].isoformat() if row['next_run_at'] else '',
                   row['ends_at'].isoformat() if row['ends_at'] else '', row['sent'], row['failed']])
    ws.freeze_panes = 'A2'
    ws.auto_filter.ref = ws.dimensions
    for col, width in {'A':10,'B':32,'C':16,'D':24,'E':14,'F':12,'G':25,'H':25,'I':25,'J':12,'K':12}.items():
        ws.column_dimensions[col].width = width
    buffer = io.BytesIO()
    wb.save(buffer)
    filename = 'utronix-pulse-campaigns.xlsx'
    await c.message.answer_document(BufferedInputFile(buffer.getvalue(), filename=filename), caption='📊 Экспорт рассылок UTRONIX PULSE')
    await c.answer('Файл подготовлен')

@dp.callback_query(F.data == 'audit')
async def audit(c: CallbackQuery):
    if not await db.is_admin(c.from_user.id):
        return await c.answer('Нет доступа', show_alert=True)
    async with db.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT actor_user_id,action,entity_type,entity_id,details,created_at
            FROM audit_log ORDER BY id DESC LIMIT 30
        """)
    if not rows:
        await c.message.answer('Журнал пока пуст.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ]))
    else:
        lines = ['<b>🧾 Последние действия</b>']
        for row in rows:
            when = row['created_at'].astimezone(TZ).strftime('%d.%m %H:%M')
            detail = html.escape(str(row['details']))[:180]
            lines.append(f'\n• <b>{html.escape(row["action"])}</b> — {html.escape(row["entity_type"] or "")} {html.escape(row["entity_id"] or "")}\n  Кто: <code>{row["actor_user_id"] or "system"}</code> · {when}\n  {detail}')
        await c.message.answer('\n'.join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ]))
    await c.answer()


@dp.callback_query(F.data.startswith('retry:'))
async def retry_failed(c: CallbackQuery):
    try:
        cid = int(c.data.split(':', 1)[1])
    except ValueError:
        return await c.answer('Некорректный ID', show_alert=True)
    async with db.pool.acquire() as conn:
        campaign = await conn.fetchrow(
            "SELECT id,title,source_chat_id,source_message_id FROM campaigns WHERE id=$1 AND ($2::boolean OR owner_user_id=$3)",
            cid, await db.is_admin(c.from_user.id), c.from_user.id
        )
        if not campaign:
            return await c.answer('Рассылка не найдена или нет доступа', show_alert=True)
        failed = await conn.fetch("""
            SELECT d.chat_id,d.scheduled_at FROM deliveries d
            JOIN channels ch ON ch.chat_id=d.chat_id AND ch.active=TRUE
            WHERE d.campaign_id=$1 AND d.status='failed'
            ORDER BY d.scheduled_at DESC LIMIT 100
        """, cid)
    if not failed:
        return await c.answer('Нет ошибок для повтора или каналы отключены', show_alert=True)
    sent = 0
    errors = 0
    for row in failed:
        try:
            await bot.copy_message(chat_id=row['chat_id'], from_chat_id=campaign['source_chat_id'],
                                   message_id=campaign['source_message_id'])
            async with db.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE deliveries SET status='sent',error=NULL,sent_at=now() WHERE campaign_id=$1 AND chat_id=$2 AND scheduled_at=$3 AND status='failed'",
                    cid, row['chat_id'], row['scheduled_at']
                )
            sent += 1
        except Exception as exc:
            errors += 1
            async with db.pool.acquire() as conn:
                await conn.execute(
                    "UPDATE deliveries SET error=$4 WHERE campaign_id=$1 AND chat_id=$2 AND scheduled_at=$3",
                    cid, row['chat_id'], row['scheduled_at'], str(exc)[:500]
                )
        await asyncio.sleep(SEND_DELAY)
    await db.log_event(c.from_user.id, 'failed_deliveries_retried', 'campaign', str(cid), {'sent': sent, 'failed': errors})
    await c.message.answer(f'<b>Повтор публикаций #{cid}</b>\nУспешно: {sent}\nОшибок осталось: {errors}')
    await c.answer('Повтор завершён')

@dp.callback_query(F.data == 'access_list')
async def access_list(c: CallbackQuery):
    if not await db.is_admin(c.from_user.id):
        return await c.answer('Нет доступа', show_alert=True)
    async with db.pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT user_id, username, first_name, granted_at FROM users WHERE access_granted=TRUE ORDER BY granted_at DESC NULLS LAST LIMIT 30"
        )
    if not rows:
        await c.message.answer('Пока нет пользователей с выданным доступом.', reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ]))
    else:
        lines = ['<b>Пользователи с пожизненным доступом</b>']
        for row in rows:
            label = '@' + row['username'] if row['username'] else str(row['user_id'])
            name = html.escape(row['first_name'] or '')
            lines.append(f'• {html.escape(label)} {name} — <code>{row["user_id"]}</code>')
        lines.append('')
        lines.append('Команды: /grant @username и /revoke @username')
        await c.message.answer('\n'.join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ]))
    await c.answer()

@dp.callback_query(F.data == 'stats')
async def stats(c: CallbackQuery):
    if not await db.is_admin(c.from_user.id): return await c.answer('Нет доступа', show_alert=True)
    async with db.pool.acquire() as conn:
        ch=await conn.fetchval('SELECT count(*) FROM channels WHERE active=TRUE')
        camps=await conn.fetchval("SELECT count(*) FROM campaigns WHERE status='active'")
        sent=await conn.fetchval("SELECT count(*) FROM deliveries WHERE status='sent'")
        failed=await conn.fetchval("SELECT count(*) FROM deliveries WHERE status='failed'")
        users=await conn.fetchval('SELECT count(*) FROM users')
        paid=await conn.fetchval('SELECT count(*) FROM users WHERE access_granted=TRUE')
        invoices=await conn.fetchval("SELECT count(*) FROM payment_invoices WHERE status='pending'")
        total_campaigns=await conn.fetchval('SELECT count(*) FROM campaigns')
    await c.message.answer(
        f'<b>📊 Статистика UTRONIX PULSE</b>\n\n'
        f'<b>Платформа</b>\n'
        f'• Пользователей: {users}\n'
        f'• С доступом: {paid}\n'
        f'• Ожидают оплату: {invoices}\n'
        f'• Подключённых каналов: {ch}\n\n'
        f'<b>Рассылки</b>\n'
        f'• Всего кампаний: {total_campaigns}\n'
        f'• Активных: {camps}\n'
        f'• Успешных публикаций: {sent}\n'
        f'• Ошибок отправки: {failed}',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ])
    )
    await c.answer()




# ===================== UTRONIX SCAM BASE =====================
SCAM_CATEGORIES = ["Оплата без товара/услуги", "Подмена условий сделки", "Фишинг/кража аккаунта", "Другое"]

def scam_card(status: str, target: str, telegram_id: str = "", count: int = 0, categories: str = "", avatar: bytes | None = None, profile_name: str = "", added_at: str = "", reviewer: str = "") -> bytes:
    """Detailed UTRONIX account-intelligence card; unavailable facts stay explicitly unavailable."""
    w, h = 1200, 900
    alert = status == "RECORD"
    accent = (255, 91, 112) if alert else (61, 220, 166)
    bg, panel, border = (7, 14, 22), (14, 27, 37), (43, 64, 75)
    muted, white = (151, 170, 184), (241, 246, 249)
    im = Image.new("RGB", (w, h), bg)
    dr = ImageDraw.Draw(im)
    try:
        regular_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
        bold_path = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        regular = ImageFont.truetype(regular_path, 22)
        medium = ImageFont.truetype(regular_path, 21)
        small = ImageFont.truetype(regular_path, 17)
        bold = ImageFont.truetype(bold_path, 42)
        brand = ImageFont.truetype(bold_path, 34)
    except Exception:
        regular = medium = small = bold = brand = ImageFont.load_default()
    def fit(text: str, path: str, size: int, max_width: int, minimum: int = 15):
        while size > minimum:
            font = ImageFont.truetype(path, size)
            box = dr.textbbox((0, 0), text, font=font)
            if box[2] - box[0] <= max_width:
                return font
            size -= 1
        return ImageFont.truetype(path, minimum)
    dr.rounded_rectangle((24, 24, 1176, 876), radius=38, fill=(9, 18, 27), outline=(48, 73, 82), width=2)
    dr.text((82, 62), "UTRONIX", font=brand, fill=white)
    dr.text((84, 111), "SCAM BASE  /  ACCOUNT INTELLIGENCE", font=small, fill=muted)
    pill_text = "ЗАПИСЬ НАЙДЕНА" if alert else "ПРОВЕРКА ПРОЙДЕНА"
    pill = (790, 76, 1118, 128)
    dr.rounded_rectangle(pill, radius=26, fill=(17, 43, 43), outline=accent, width=2)
    pb = dr.textbbox((0, 0), pill_text, font=small)
    dr.text((pill[0] + (pill[2]-pill[0]-(pb[2]-pb[0]))/2, 93), pill_text, font=small, fill=(225, 246, 239))
    dr.line((82, 158, 1118, 158), fill=border, width=2)
    cx, cy, radius = 190, 300, 100
    dr.ellipse((cx-radius-7, cy-radius-7, cx+radius+7, cy+radius+7), outline=accent, width=5)
    avatar_image = None
    if avatar:
        try:
            avatar_image = Image.open(io.BytesIO(avatar)).convert("RGB")
        except Exception:
            pass
    if avatar_image:
        side = min(avatar_image.size)
        left, top = (avatar_image.width-side)//2, (avatar_image.height-side)//2
        avatar_image = avatar_image.crop((left, top, left+side, top+side)).resize((radius*2, radius*2), Image.Resampling.LANCZOS)
        mask = Image.new("L", (radius*2, radius*2), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, radius*2-1, radius*2-1), fill=255)
        im.paste(avatar_image, (cx-radius, cy-radius), mask)
        dr = ImageDraw.Draw(im)
    else:
        dr.ellipse((cx-radius, cy-radius, cx+radius, cy+radius), fill=(24, 42, 54))
        initials = (target.lstrip("@").strip()[:2] or "TG").upper()
        ib = dr.textbbox((0, 0), initials, font=bold)
        dr.text((cx-(ib[2]-ib[0])/2, cy-(ib[3]-ib[1])/2-4), initials, font=bold, fill=white)
    dr.ellipse((cx+59, cy+59, cx+85, cy+85), fill=accent, outline=bg, width=5)
    dr.text((342, 218), "ПРОФИЛЬ", font=small, fill=muted)
    shown_name = (profile_name or target or "Не указано").strip()
    if len(shown_name) > 32:
        shown_name = shown_name[:31] + "…"
    dr.text((342, 252), shown_name, font=fit(shown_name, bold_path, 42, 720, 24), fill=white)
    dr.text((344, 316), target[:45], font=medium, fill=(211, 224, 232))
    id_text = ("TELEGRAM ID  ·  " + telegram_id) if telegram_id else "TELEGRAM ID  ·  не получен"
    dr.text((344, 354), id_text[:55], font=small, fill=muted)
    dr.rounded_rectangle((82, 430, 1118, 690), radius=20, fill=panel, outline=border, width=2)
    dr.text((108, 454), "ЛИЧНОСТЬ", font=small, fill=muted)
    dr.text((108, 492), "Имя профиля", font=small, fill=muted)
    dr.text((108, 520), (profile_name or "Нет данных")[:48], font=medium, fill=white)
    dr.text((610, 492), "Дополнительные сведения", font=small, fill=muted)
    dr.text((610, 520), "Проверяются по доступным данным", font=medium, fill=white)
    dr.line((108, 562, 1092, 562), fill=border, width=2)
    dr.text((108, 582), "СТАТУС В БАЗЕ", font=small, fill=muted)
    if alert:
        dr.text((108, 615), "Подтверждённая модератором запись", font=medium, fill=accent)
        dr.text((108, 650), "Категория: " + (categories or "Не указана")[:58], font=small, fill=white)
        dr.text((610, 615), "Одобренных записей: " + str(count), font=medium, fill=white)
        dr.text((610, 650), "Добавлено в базу: " + (added_at or "дата неизвестна"), font=small, fill=muted)
        if reviewer:
            dr.text((610, 674), "Проверил администратор: " + reviewer[:25], font=small, fill=muted)
    else:
        dr.text((108, 615), "Одобренных записей не найдено", font=medium, fill=accent)
        dr.text((108, 650), "Это не является гарантией безопасности сделки.", font=small, fill=white)
        dr.text((610, 615), "Уровень риска: не рассчитывается", font=medium, fill=white)
        dr.text((610, 650), "Информация о профиле может быть неполной.", font=small, fill=muted)
    dr.rounded_rectangle((82, 724, 1118, 812), radius=16, fill=(14, 27, 37), outline=border, width=2)
    notice = ("ПОДТВЕРЖДЁННЫЙ РИСК — изучите доказательства и будьте осторожны." if alert else "Нет совпадений в базе. Проверяйте условия сделки самостоятельно.")
    dr.text((108, 753), notice, font=fit(notice, regular_path, 21, 970, 16), fill=white)
    dr.line((82, 832, 1118, 832), fill=border, width=2)
    dr.text((84, 844), "UTRONIX SCAM BASE  ·  Информационная проверка, не юридическое заключение", font=small, fill=muted)
    out = io.BytesIO()
    im.save(out, format="PNG", optimize=True)
    return out.getvalue()

async def scam_avatar(user_id: int | None) -> bytes | None:
    """Fetch Telegram profile photo when the target's numeric ID is known."""
    if not user_id:
        return None
    try:
        photos = await bot.get_user_profile_photos(user_id=user_id, limit=1)
        if not photos.photos:
            return None
        photo = photos.photos[0][-1]
        file = await bot.get_file(photo.file_id)
        buffer = io.BytesIO()
        await bot.download_file(file.file_path, destination=buffer)
        return buffer.getvalue() or None
    except Exception:
        log.info("Could not fetch Telegram avatar for user_id=%s", user_id, exc_info=True)
        return None


def parse_scam_target(raw: str):
    value = (raw or "").strip()
    value = re.sub(r"^https?://", "", value, flags=re.I).rstrip("/")
    value = re.sub(r"^(www\.)?t\.me/", "", value, flags=re.I)
    if value.startswith("@"):
        value = value[1:]
    if value.isdigit():
        return ("id", int(value), str(value))
    if re.fullmatch(r"[A-Za-z0-9_]{5,32}", value):
        return ("username", value.lower(), "@" + value)
    return None

SCAM_MENU = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="🔎 Проверить аккаунт", callback_data="scam_search")],
    [InlineKeyboardButton(text="🚩 Подать жалобу", callback_data="scam_report")],
    [InlineKeyboardButton(text="📋 Мои жалобы", callback_data="scam_history")],
    [InlineKeyboardButton(text="📊 Статистика базы", callback_data="scam_stats")],
    [InlineKeyboardButton(text="🛡 Модерация жалоб", callback_data="scam_moderation")],
    [InlineKeyboardButton(text="ℹ️ Как это работает", callback_data="scam_rules")],
    [InlineKeyboardButton(text="🏠 Главное меню", callback_data="home")]
])
SCAM_CANCEL = InlineKeyboardMarkup(inline_keyboard=[
    [InlineKeyboardButton(text="✖️ Отменить", callback_data="scam_cancel")]
])

@dp.callback_query(F.data == 'scaminfo')
async def scam_info(c: CallbackQuery):
    await c.answer()
    await c.message.answer(
        '<tg-emoji emoji-id="6208721705674744655">🇸🇻</tg-emoji> <b>UTRONIX SCAM BASE</b>\n'
        "Проверяйте профиль перед сделкой или отправляйте доказательства подозрительной активности.\n\n"
        "Выберите действие:",
        reply_markup=SCAM_MENU
    )

@dp.callback_query(F.data == "scam_stats")
async def scam_stats(c: CallbackQuery):
    await c.answer()
    async with db.pool.acquire() as conn:
        stats = await conn.fetchrow("""
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE status='pending') AS pending,
                   count(*) FILTER (WHERE status='approved') AS approved,
                   count(*) FILTER (WHERE status='rejected') AS rejected
            FROM scam_reports
        """)
        profiles = await conn.fetchval("SELECT count(*) FROM scam_records")
    await c.message.answer(
        "<b>📊 Статистика UTRONIX SCAM BASE</b>\n"
        f"Всего жалоб: <b>{stats['total']}</b>\n"
        f"Ожидают модерации: <b>{stats['pending']}</b>\n"
        f"Одобрено: <b>{stats['approved']}</b>\n"
        f"Отклонено: <b>{stats['rejected']}</b>\n"
        f"Записей в базе: <b>{profiles}</b>\n\n"
        "<i>Статистика отражает только обращения, прошедшие через эту базу.</i>",
        reply_markup=SCAM_MENU
    )

@dp.callback_query(F.data == "scam_history")
async def scam_history(c: CallbackQuery):
    await c.answer()
    async with db.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id,target_username,target_id,category,status,created_at
            FROM scam_reports WHERE reporter_id=$1 ORDER BY created_at DESC LIMIT 10
        """, c.from_user.id)
    if not rows:
        await c.message.answer("Вы ещё не отправляли жалобы.", reply_markup=SCAM_MENU)
        return
    labels = {"pending": "⏳ На проверке", "approved": "✅ Одобрена", "rejected": "❌ Отклонена"}
    lines = ["<b>📋 Ваши последние жалобы</b>"]
    for row in rows:
        target = ("@" + row["target_username"]) if row["target_username"] else ("ID " + str(row["target_id"]))
        created = row["created_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
        lines.append(f"\n<b>#{row['id']}</b> · {html.escape(target)}\n{html.escape(row['category'])} · {labels.get(row['status'], row['status'])}\n<i>{created}</i>")

    await c.message.answer("\n".join(lines))
    for row in rows:
        target = ("@" + row["target_username"]) if row["target_username"] else ("ID " + str(row["target_id"]))
        await c.message.answer(
            f"Жалоба #{row['id']} · {html.escape(target)}",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="📂 Открыть карточку дела", callback_data=f"scamcase:{row['id']}")
            ]])
        )
    await c.message.answer("Меню SCAM BASE:", reply_markup=SCAM_MENU)

@dp.callback_query(F.data == "scam_moderation")
async def scam_moderation(c: CallbackQuery):
    if not await db.is_scam_admin(c.from_user.id):
        return await c.answer("Только для администраторов", show_alert=True)
    await c.answer()
    async with db.pool.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id,reporter_id,target_username,target_id,category,evidence,evidence_type,created_at
            FROM scam_reports WHERE status='pending' ORDER BY created_at ASC LIMIT 10
        """)
    if not rows:
        await c.message.answer("Очередь пуста. Новых жалоб на проверку нет.", reply_markup=SCAM_MENU)
        return
    await c.message.answer("<b>🛡 Очередь модерации</b>\nПоказаны первые 10 ожидающих жалоб.")
    for row in rows:
        target = ("@" + row["target_username"]) if row["target_username"] else ("ID " + str(row["target_id"]))
        created = row["created_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
        keyboard = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📂 Карточка дела", callback_data=f"scamcase:{row['id']}")],
            [InlineKeyboardButton(text="✅ Одобрить", callback_data=f"scamapprove:{row['id']}"),
             InlineKeyboardButton(text="❌ Отклонить", callback_data=f"scamreject:{row['id']}")]
        ])
        await c.message.answer(
            f"<b>Жалоба #{row['id']}</b>\nЦель: <code>{html.escape(target)}</code>\n"
            f"Категория: {html.escape(row['category'])}\nОтправитель: <code>{row['reporter_id']}</code>\n"
            f"Доказательство: {row['evidence_type']} · {created}",
            reply_markup=keyboard
        )
        if row["evidence_type"] == "photo":
            await c.message.answer_photo(row["evidence"], caption=f"Доказательство к жалобе #{row['id']}")
        elif row["evidence_type"] == "document":
            await c.message.answer_document(row["evidence"], caption=f"Доказательство к жалобе #{row['id']}")
        else:
            await c.message.answer(f"Ссылка/материал: {html.escape(row['evidence'])}")

@dp.callback_query(F.data.startswith("scamcase:"))
async def scam_case(c: CallbackQuery):
    rid = int(c.data.split(":", 1)[1])
    await c.answer()
    async with db.pool.acquire() as conn:
        report = await conn.fetchrow("""
            SELECT id,reporter_id,target_username,target_id,category,evidence,evidence_type,
                   status,reviewed_by,reviewed_at,created_at
            FROM scam_reports WHERE id=$1
        """, rid)
        if not report:
            return await c.message.answer("Жалоба не найдена.")
        if report["reporter_id"] != c.from_user.id and not await db.is_scam_admin(c.from_user.id):
            return await c.message.answer("Эта карточка доступна только автору жалобы и администраторам.")
        related = await conn.fetch("""
            SELECT id,category,status,created_at,reviewed_by,reviewed_at
            FROM scam_reports
            WHERE ($1::bigint IS NOT NULL AND target_id=$1)
               OR ($2::text IS NOT NULL AND lower(target_username)=lower($2))
            ORDER BY created_at DESC LIMIT 15
        """, report["target_id"], report["target_username"])
    labels = {"pending":"⏳ На проверке","approved":"✅ Одобрена","rejected":"❌ Отклонена"}
    target = ("@" + report["target_username"]) if report["target_username"] else ("ID " + str(report["target_id"]))
    created = report["created_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M")
    lines = [
        f"<b>📂 Карточка дела #{rid}</b>",
        f"Профиль: <code>{html.escape(target)}</code>",
        f"Категория: {html.escape(report['category'])}",
        f"Статус: <b>{labels.get(report['status'], report['status'])}</b>",
        f"Заявитель ID: <code>{report['reporter_id']}</code>",
        f"Создано: {created}",
        f"Доказательство: {report['evidence_type']}",
    ]
    if report["reviewed_by"]:
        reviewed = report["reviewed_at"].astimezone(TZ).strftime("%d.%m.%Y %H:%M") if report["reviewed_at"] else "—"
        lines.append(f"Решение модератора ID: <code>{report['reviewed_by']}</code> · {reviewed}")
    lines.append(f"\n<b>История по этому профилю ({len(related)})</b>")
    for item in related:
        dt = item["created_at"].astimezone(TZ).strftime("%d.%m.%Y")
        lines.append(f"#{item['id']} · {html.escape(item['category'])} · {labels.get(item['status'], item['status'])} · {dt}")
    buttons = []
    if report["status"] == "pending" and await db.is_scam_admin(c.from_user.id):
        buttons.append([
            InlineKeyboardButton(text="✅ Одобрить", callback_data=f"scamapprove:{rid}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"scamreject:{rid}")
        ])
    if report["status"] == "rejected" and report["reporter_id"] == c.from_user.id:
        buttons.append([InlineKeyboardButton(text="⚖️ Подать апелляцию", callback_data=f"scamappeal:{rid}")])
    if buttons:
        lines.append("\n<i>Доказательства доступны в сообщении ниже.</i>")
    await c.message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else SCAM_MENU)
    if report["evidence_type"] == "photo":
        await c.message.answer_photo(report["evidence"], caption=f"Доказательство к жалобе #{rid}")
    elif report["evidence_type"] == "document":
        await c.message.answer_document(report["evidence"], caption=f"Доказательство к жалобе #{rid}")
    else:
        await c.message.answer(f"Ссылка на доказательство: {html.escape(report['evidence'])}")

@dp.callback_query(F.data.startswith("scamappeal:"))
async def scam_appeal(c: CallbackQuery, state: FSMContext):
    rid = int(c.data.split(":", 1)[1])
    async with db.pool.acquire() as conn:
        report = await conn.fetchrow("SELECT reporter_id,status FROM scam_reports WHERE id=$1", rid)
    if not report or report["reporter_id"] != c.from_user.id or report["status"] != "rejected":
        return await c.answer("Апелляция недоступна для этой жалобы.", show_alert=True)
    await state.clear()
    await state.update_data(appeal_report_id=rid)
    await state.set_state(Flow.scam_evidence)
    await c.answer()
    await c.message.answer(
        f"⚖️ Апелляция к жалобе #{rid}\nПришлите новые доказательства или ссылку и пояснение одним сообщением.",
        reply_markup=SCAM_CANCEL
    )

@dp.callback_query(F.data == "scam_rules")
async def scam_rules(c: CallbackQuery):
    await c.answer()
    await c.message.answer(
        '<tg-emoji emoji-id="6208428784610189903">🇸🇻</tg-emoji> <b>Как работает SCAM BASE</b>\n'
        "• Поиск проверяет только одобренные модератором записи.\n"
        "• Жалобы сначала проверяются администрацией.\n"
        "• Отсутствие совпадений не гарантирует безопасность.\n"
        "• Отправляйте только материалы, относящиеся к конкретной сделке или аккаунту.",
        reply_markup=SCAM_MENU
    )

@dp.callback_query(F.data == "scam_search")
async def scam_search_start(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await state.set_state(Flow.scam_search)
    await c.message.answer(
        '<tg-emoji emoji-id="6208259412574872037">🇸🇻</tg-emoji> <b>Проверка аккаунта</b>\n'
        "Пришлите одним сообщением @username, Telegram ID или ссылку на профиль t.me.\n"
        "Например: <code>@username</code>",
        reply_markup=SCAM_CANCEL
    )

@dp.message(Command("scamadmin_add"))
async def scamadmin_add(m: Message):
    if not await db.is_admin(m.from_user.id):
        return await m.answer("Назначать администраторов SCAM BASE может только главный администратор бота.")
    parts=(m.text or "").split(maxsplit=1)
    if len(parts)!=2 or not parts[1].strip().isdigit():
        return await m.answer("Формат: /scamadmin_add TELEGRAM_ID")
    uid=int(parts[1].strip())
    if await db.is_admin(uid):
        return await m.answer("Этот пользователь уже главный администратор бота.")
    async with db.pool.acquire() as conn:
        await conn.execute("INSERT INTO scam_admins(user_id,added_by) VALUES($1,$2) ON CONFLICT(user_id) DO UPDATE SET added_by=EXCLUDED.added_by",uid,m.from_user.id)
    await db.log_event(m.from_user.id,"scam_admin_added","user",str(uid))
    await m.answer(f"✅ Пользователь <code>{uid}</code> назначен администратором SCAM BASE.")
    try: await bot.send_message(uid,"Вам выданы права администратора UTRONIX SCAM BASE. Для добавления записи используйте: скам @username и приложите доказательство.")
    except Exception: pass

@dp.message(Command("scamadmin_remove"))
async def scamadmin_remove(m: Message):
    if not await db.is_admin(m.from_user.id):
        return await m.answer("Снимать администраторов SCAM BASE может только главный администратор бота.")
    parts=(m.text or "").split(maxsplit=1)
    if len(parts)!=2 or not parts[1].strip().isdigit():
        return await m.answer("Формат: /scamadmin_remove TELEGRAM_ID")
    uid=int(parts[1].strip())
    async with db.pool.acquire() as conn:
        result=await conn.execute("DELETE FROM scam_admins WHERE user_id=$1",uid)
    await db.log_event(m.from_user.id,"scam_admin_removed","user",str(uid))
    await m.answer("✅ Права администратора SCAM BASE сняты." if result.endswith("1") else "Этот пользователь не был администратором SCAM BASE.")

@dp.message(F.text.regexp(r"(?i)^скам\s+"))
@dp.message(F.caption.regexp(r"(?i)^скам\s+"))
async def scam_admin_add_record(m: Message):
    if not await db.is_scam_admin(m.from_user.id):
        return await m.answer("Добавлять записи через «скам @username» могут только администраторы SCAM BASE.")
    raw=(m.caption or m.text or "").strip()
    match=re.match(r"(?i)^скам\s+(@?[A-Za-z0-9_]{5,32}|https?://t\.me/[A-Za-z0-9_]{5,32})(?:\s+([\s\S]*))?$",raw)
    if not match:
        return await m.answer("Формат: скам @username, затем описание/ссылка или приложите фото/документ с пояснением.")
    parsed=parse_scam_target(match.group(1))
    if not parsed or parsed[0]!="username":
        return await m.answer("Нужен username или ссылка t.me/username.")
    _,username,label=parsed
    details=(match.group(2) or "").strip()[:3000]
    if m.photo:
        evidence,evidence_type=m.photo[-1].file_id,"photo"
    elif m.document:
        evidence,evidence_type=m.document.file_id,"document"
    elif re.search(r"https?://\S+",details):
        evidence,evidence_type=details,"link"
    elif details:
        evidence,evidence_type=details,"text"
    else:
        return await m.answer("Добавьте подтверждение: текст с описанием, ссылку, фото или документ.")
    async with db.pool.acquire() as conn:
        async with conn.transaction():
            rid=await conn.fetchval("""INSERT INTO scam_reports
                (reporter_id,target_username,evidence,evidence_type,category,status,reviewed_by,reviewed_at,details)
                VALUES($1,$2,$3,$4,'Добавлено администратором','approved',$1,now(),$5) RETURNING id""",
                m.from_user.id,username,evidence,evidence_type,details or None)
            record_id=await conn.fetchval("""INSERT INTO scam_records(target_username,category,source_report_id)
                VALUES($1,'Добавлено администратором',$2) RETURNING id""",username,rid)
    await db.log_event(m.from_user.id,"scam_admin_record_added","scam_record",str(record_id),{"username":username,"evidence_type":evidence_type,"report_id":rid})
    await m.answer(f"✅ Запись <b>#{record_id}</b> добавлена в SCAM BASE. Профиль: <code>{html.escape(label)}</code>. Добавил администратор ID <code>{m.from_user.id}</code>.")

@dp.message(Command("scam"))
async def scam_command(m: Message, state: FSMContext):
    if not await guard(m): return
    parts = (m.text or "").split(maxsplit=1)
    if len(parts) == 2:
        await scam_lookup(m, parts[1])
    else:
        await state.clear()
        await state.set_state(Flow.scam_search)
        await m.answer(
            "🔎 <b>Проверка аккаунта</b>\n"
            "Пришлите @username, Telegram ID или ссылку на профиль t.me.",
            reply_markup=SCAM_CANCEL
        )

@dp.message(Flow.scam_search)
async def scam_search_input(m: Message, state: FSMContext):
    parsed = parse_scam_target(m.text or "")
    if not parsed:
        return await m.answer(
            "Не получилось распознать профиль.\n"
            "Отправьте @username, числовой Telegram ID или ссылку вида https://t.me/username.",
            reply_markup=SCAM_CANCEL
        )
    await state.clear()
    await scam_lookup(m, m.text)

async def scam_lookup(m: Message, raw: str):
    parsed = parse_scam_target(raw)
    if not parsed:
        return await m.answer("Не удалось распознать профиль. Отправьте @username, Telegram ID или ссылку t.me.")
    kind, value, label = parsed
    async with db.pool.acquire() as conn:
        if kind == "id":
            rows = await conn.fetch("""SELECT sr.target_username,sr.target_id,sr.category,sr.created_at,rep.evidence,rep.evidence_type,rep.reviewed_by,rep.reviewed_at FROM scam_records sr JOIN scam_reports rep ON rep.id=sr.source_report_id WHERE sr.target_id=$1 ORDER BY sr.created_at DESC""", value)
            identity = await conn.fetchrow("SELECT user_id,username,first_name FROM users WHERE user_id=$1", value)
        else:
            rows = await conn.fetch("""SELECT sr.target_username,sr.target_id,sr.category,sr.created_at,rep.evidence,rep.evidence_type,rep.reviewed_by,rep.reviewed_at FROM scam_records sr JOIN scam_reports rep ON rep.id=sr.source_report_id WHERE lower(sr.target_username)=$1 ORDER BY sr.created_at DESC""", value)
            identity = await conn.fetchrow("SELECT user_id,username,first_name FROM users WHERE lower(username)=$1 ORDER BY created_at DESC LIMIT 1", value)
    target = label if kind == "username" else ((("@"+identity["username"]) if identity and identity["username"] else label))

    # Resolve the numeric Telegram ID from every source available to the bot.
    # Bot API cannot enumerate arbitrary users by @username, but getChat may
    # resolve public chats; accept it only when Telegram returns a private user.
    avatar_user_id = int(value) if kind == "id" else None
    if avatar_user_id is None and identity and identity["user_id"]:
        avatar_user_id = int(identity["user_id"])
    if avatar_user_id is None and rows:
        known_id = rows[0]["target_id"]
        if known_id:
            avatar_user_id = int(known_id)
    if avatar_user_id is None and kind == "username":
        try:
            resolved_chat = await bot.get_chat("@" + str(value))
            if getattr(resolved_chat, "type", None) == "private":
                avatar_user_id = int(resolved_chat.id)
                profile_name = getattr(resolved_chat, "first_name", None) or ""
                if not identity:
                    identity = {"user_id": avatar_user_id, "username": getattr(resolved_chat, "username", None),
                                "first_name": profile_name}
                if getattr(resolved_chat, "username", None):
                    target = "@" + resolved_chat.username
                log.info("Resolved SCAM BASE username @%s to user_id=%s", value, avatar_user_id)
        except Exception as exc:
            log.debug("Could not resolve @%s to a Telegram account: %s", value, exc)

    avatar = await scam_avatar(avatar_user_id)
    if avatar_user_id and not avatar:
        log.info("No accessible profile photo for SCAM BASE target user_id=%s", avatar_user_id)
    # Telegram custom-emoji fallback text must match the emoji supplied by the owner.
    warning_banner = (
        '<tg-emoji emoji-id="5240152128831380666">⚡️</tg-emoji>'
        '<tg-emoji emoji-id="5240234837016596580">⚡️</tg-emoji>'
        '<tg-emoji emoji-id="5240351754616331784">⚡️</tg-emoji>'
        '<tg-emoji emoji-id="5240353678761679233">⚡️</tg-emoji>'
        '<tg-emoji emoji-id="5239992119824762362">⚡️</tg-emoji>'
    )
    profile_name = (identity["first_name"] if identity and identity["first_name"] else "")
    known_target_id = (str(value) if kind == "id" else
                       str(rows[0]["target_id"]) if rows and rows[0]["target_id"] else
                       str(identity["user_id"]) if identity and identity["user_id"] else
                       str(avatar_user_id) if avatar_user_id else "")
    if rows:
        cats = ", ".join(dict.fromkeys(r["category"] for r in rows if r["category"]))
        latest = rows[0]
        added_at = latest["created_at"].astimezone(TZ).strftime("%d.%m.%Y") if latest["created_at"] else ""
        reviewer = str(latest["reviewed_by"]) if latest["reviewed_by"] else ""
        card = scam_card("RECORD", target, known_target_id, len(rows), cats, avatar=avatar, profile_name=profile_name, added_at=added_at, reviewer=reviewer)
        caption = (
            warning_banner + '\n'
            '<tg-emoji emoji-id="6208428784610189903">🇸🇻</tg-emoji> <b>В базе есть проверенная запись</b>\n'
            f'Имя: {html.escape(profile_name or "нет данных")}\n'
            f'Профиль: {html.escape(target)}\n'
            f'Telegram ID: <code>{html.escape(known_target_id or "не получен")}</code>\n'
            f'Одобренных записей: <b>{len(rows)}</b>\n'
            f'Причины: {html.escape(cats or "не указаны")}\n'
            f'Последнее добавление: {html.escape(added_at or "дата неизвестна")}\n'
            f'Проверил администратор ID: <code>{html.escape(reviewer or "не указан")}</code>\n\n'
            'Изучите приложенные доказательства. Сведения отражают записи базы, а не юридическое заключение.'
            '<tg-emoji emoji-id="6208265077636734644">🇸🇻</tg-emoji>'
        )
    else:
        card = scam_card("CLEAN", target, known_target_id, avatar=avatar, profile_name=profile_name)
        caption = (
            warning_banner + '\n'
            '<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> <b>Совпадений не найдено</b>\n'
            f'Имя: {html.escape(profile_name or "нет данных")}\n'
            f'Профиль: {html.escape(target)}\n'
            f'Telegram ID: <code>{html.escape(known_target_id or "не получен")}</code>\n\n'
            'В базе нет одобренных записей. Это не гарантия безопасности сделки.'
            '<tg-emoji emoji-id="6208265077636734644">🇸🇻</tg-emoji>'
        )
    await m.answer_photo(BufferedInputFile(card, filename="utronix-scam-check.png"), caption=caption)
    # Attach the evidence from each approved report to the scam warning.
    if rows:
        for index, row in enumerate(rows, start=1):
            evidence = row["evidence"]
            evidence_type = row["evidence_type"]
            proof_caption = f'<tg-emoji emoji-id="6208562645855903731">🇸🇻</tg-emoji> Доказательство к проверенной записи {index}/{len(rows)}'
            try:
                if evidence_type == "photo":
                    await m.answer_photo(evidence, caption=proof_caption)
                elif evidence_type == "document":
                    await m.answer_document(evidence, caption=proof_caption)
                elif evidence_type == "link":
                    evidence_url = str(evidence).strip()
                    # Accept both a plain URL and a Markdown link saved by older reports.
                    markdown_link = re.fullmatch(r"\[([^\]]+)\]\((https?://[^\s)]+)\)", evidence_url)
                    if markdown_link:
                        evidence_url = markdown_link.group(2)
                    safe_url = html.escape(evidence_url, quote=True)
                    await m.answer(
                        proof_caption + "\n<a href=\"" + safe_url + "\">Открыть доказательство</a>",
                        disable_web_page_preview=True
                    )
            except Exception:
                log.exception("Could not send approved scam evidence for target %s", label)
                await m.answer("⚠️ Запись найдена, но доказательство не удалось прикрепить. Сообщите администратору.")

@dp.callback_query(F.data == "scam_report")
async def scam_report_start_callback(c: CallbackQuery, state: FSMContext):
    await c.answer()
    await state.clear()
    await state.set_state(Flow.scam_target)
    await c.message.answer(
        '<tg-emoji emoji-id="6208607455249703258">🇸🇻</tg-emoji> <b>Новая жалоба</b>\n'
        "Шаг 1 из 3 — <b>кого проверяем?</b>\n"
        "Пришлите @username, Telegram ID или ссылку на профиль.",
        reply_markup=SCAM_CANCEL
    )

@dp.message(Command("report"))
async def scam_report_start(m: Message, state: FSMContext):
    if not await guard(m): return
    await state.clear()
    await state.set_state(Flow.scam_target)
    await m.answer(
        "🚩 <b>Новая жалоба</b>\n"
        "Шаг 1 из 3 — <b>кого проверяем?</b>\n"
        "Пришлите @username, Telegram ID или ссылку на профиль.",
        reply_markup=SCAM_CANCEL
    )

@dp.message(Flow.scam_target)
async def scam_target_input(m: Message, state: FSMContext):
    parsed = parse_scam_target(m.text or "")
    if not parsed:
        return await m.answer(
            "Не распознал профиль. Нужны @username, Telegram ID или ссылка t.me.\n"
            "Попробуйте ещё раз или отмените действие.",
            reply_markup=SCAM_CANCEL
        )
    kind, value, label = parsed
    await state.update_data(scam_kind=kind, scam_value=value, scam_label=label)
    await state.set_state(Flow.scam_category)
    rows = [[InlineKeyboardButton(text=cat, callback_data=f"scamcat:{i}")]
            for i, cat in enumerate(SCAM_CATEGORIES)]
    rows.append([InlineKeyboardButton(text="✖️ Отменить", callback_data="scam_cancel")])
    await m.answer(
        f'<tg-emoji emoji-id="5240353678761679233">⚡️</tg-emoji> <b>Шаг 2 из 3 — причина жалобы</b>\n'
        f"Профиль: <code>{html.escape(label)}</code>\n"
        "Выберите наиболее подходящую категорию:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )

@dp.callback_query(F.data.startswith("scamcat:"))
async def scam_category_selected(c: CallbackQuery, state: FSMContext):
    if await state.get_state() != Flow.scam_category.state:
        return await c.answer("Сначала начните подачу жалобы заново.", show_alert=True)
    try:
        index = int(c.data.split(":", 1)[1])
        category = SCAM_CATEGORIES[index]
    except (ValueError, IndexError):
        return await c.answer("Категория не найдена.", show_alert=True)
    await state.update_data(scam_category=category)
    await state.set_state(Flow.scam_evidence)
    await c.answer()
    await c.message.answer(
        '<tg-emoji emoji-id="5239992119824762362">⚡️</tg-emoji> <b>Шаг 3 из 3 — доказательство</b>\n'
        f"Категория: <b>{html.escape(category)}</b>\n\n"
        "Пришлите фото, документ или ссылку на доказательство.\n"
        "При необходимости добавьте пояснение к фото/файлу в подписи.",
        reply_markup=SCAM_CANCEL
    )

@dp.message(Flow.scam_evidence)
async def scam_evidence_input(m: Message, state: FSMContext):
    evidence = None
    evidence_type = None
    if m.photo:
        evidence, evidence_type = m.photo[-1].file_id, "photo"
    elif m.document:
        evidence, evidence_type = m.document.file_id, "document"
    elif m.text and re.search(r"https?://\S+", m.text):
        evidence, evidence_type = m.text.strip()[:2000], "link"
    if not evidence:
        return await m.answer(
            "Нужно приложить фото, документ или ссылку https://…\n"
            "Жалоба отправится на проверку только вместе с доказательством.",
            reply_markup=SCAM_CANCEL
        )
    data = await state.get_data()
    if data.get("appeal_report_id"):
        old_rid = int(data["appeal_report_id"])
        async with db.pool.acquire() as conn:
            rid = await conn.fetchval(
                """INSERT INTO scam_reports(reporter_id,target_username,target_id,evidence,evidence_type,category,status)
                   SELECT reporter_id,target_username,target_id,$2,$3,category,'pending'
                   FROM scam_reports WHERE id=$1 RETURNING id""",
                old_rid, evidence, evidence_type
            )
        await state.clear()
        await db.log_event(m.from_user.id, "scam_appeal_submitted", "scam_report", str(old_rid), {"new_report_id": rid})
        await m.answer(f"⚖️ Апелляция отправлена как новое обращение #{rid}. Она поступит на повторную модерацию.", reply_markup=SCAM_MENU)
        admins = await db.admin_ids()
        for admin_id in admins:
            try:
                await bot.send_message(admin_id, f"⚖️ Апелляция по жалобе #{old_rid}. Новое обращение #{rid} ожидает проверки.")
            except Exception:
                log.info("Could not notify admin %s about appeal %s", admin_id, rid)
        return
    async with db.pool.acquire() as conn:
        duplicate = await conn.fetchval(
            """SELECT id FROM scam_reports
               WHERE status='pending'
                 AND (($1::bigint IS NOT NULL AND target_id=$1)
                   OR ($2::text IS NOT NULL AND lower(target_username)=lower($2)))
               ORDER BY created_at DESC LIMIT 1""",
            data["scam_value"] if data["scam_kind"] == "id" else None,
            data["scam_value"] if data["scam_kind"] == "username" else None
        )
        if duplicate:
            await state.clear()
            return await m.answer(
                f"Похожая жалоба #{duplicate} уже ожидает модерации. Повторно отправлять её не нужно.",
                reply_markup=SCAM_MENU
            )
        rid = await conn.fetchval(
            """INSERT INTO scam_reports(reporter_id,target_username,target_id,evidence,evidence_type,category,status)
               VALUES($1,$2,$3,$4,$5,$6,'pending') RETURNING id""",
            m.from_user.id, data["scam_value"] if data["scam_kind"] == "username" else None,
            data["scam_value"] if data["scam_kind"] == "id" else None, evidence, evidence_type,
            data.get("scam_category") or "Другое"
        )
    await state.clear()
    await db.log_event(m.from_user.id, "scam_report_submitted", "scam_report", str(rid),
                       {"target": data["scam_label"], "evidence_type": evidence_type,
                        "category": data.get("scam_category")})
    await m.answer(
        f'<tg-emoji emoji-id="6208304075939782420">⭐</tg-emoji> <b>Жалоба #{rid} отправлена</b>\n'
        f"Профиль: <code>{html.escape(data['scam_label'])}</code>\n"
        f"Категория: <b>{html.escape(data.get('scam_category') or 'Другое')}</b>\n"
        "Статус: ожидает проверки администратора.\n"
        "До одобрения запись не появится в поиске.",
        reply_markup=SCAM_MENU
    )
    admins = await db.admin_ids()
    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Одобрить", callback_data=f"scamapprove:{rid}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"scamreject:{rid}")
    ]])
    target_desc = html.escape(data["scam_label"])
    for admin_id in admins:
        try:
            await bot.send_message(
                admin_id,
                f'<tg-emoji emoji-id="6208265077636734644">🇸🇻</tg-emoji> <b>Новая жалоба #{rid}</b>\n'
                f"Цель: {target_desc}\n"
                f"Категория: <b>{html.escape(data.get('scam_category') or 'Другое')}</b>\n"
                f"Отправитель ID: <code>{m.from_user.id}</code>\n"
                f"Тип доказательства: {evidence_type}",
                reply_markup=keyboard
            )
            if evidence_type in ("photo", "document"):
                if evidence_type == "document":
                    await bot.send_document(admin_id, evidence)
                else:
                    await bot.send_photo(admin_id, evidence)
            else:
                await bot.send_message(admin_id, html.escape(evidence))
        except Exception:
            log.exception("Could not notify admin %s about scam report %s", admin_id, rid)

@dp.callback_query(F.data == "scam_cancel")
async def scam_cancel(c: CallbackQuery, state: FSMContext):
    await state.clear()
    await c.answer("Действие отменено")
    await c.message.answer("Действие отменено. Вы можете начать заново.", reply_markup=SCAM_MENU)

@dp.callback_query(F.data.startswith("scamapprove:"))
async def scam_approve(c: CallbackQuery):
    if not await db.is_scam_admin(c.from_user.id):
        return await c.answer("Только администратор", show_alert=True)
    rid = int(c.data.split(":",1)[1])
    async with db.pool.acquire() as conn:
        async with conn.transaction():
            report = await conn.fetchrow("SELECT * FROM scam_reports WHERE id=$1 FOR UPDATE", rid)
            if not report or report["status"] != "pending":
                return await c.answer("Жалоба уже обработана или не найдена", show_alert=True)
            await conn.execute("UPDATE scam_reports SET status='approved',reviewed_by=$2,reviewed_at=now() WHERE id=$1", rid, c.from_user.id)
            await conn.execute(
                """INSERT INTO scam_records(target_username,target_id,category,source_report_id)
                   VALUES($1,$2,$3,$4) ON CONFLICT(source_report_id) DO NOTHING""",
                report["target_username"], report["target_id"], report["category"] or "Другое", rid
            )
    await db.log_event(c.from_user.id, "scam_report_approved", "scam_report", str(rid))
    try:
        await bot.send_message(report["reporter_id"], f"✅ Ваша жалоба #{rid} проверена и одобрена. Запись добавлена в SCAM BASE.")
    except Exception:
        log.info("Could not notify reporter for approved report %s", rid)
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Запись одобрена")
    await c.message.answer(f"✅ Жалоба #{rid} одобрена и добавлена в поиск.")

@dp.callback_query(F.data.startswith("scamreject:"))
async def scam_reject(c: CallbackQuery):
    if not await db.is_scam_admin(c.from_user.id):
        return await c.answer("Только администратор", show_alert=True)
    rid = int(c.data.split(":",1)[1])
    async with db.pool.acquire() as conn:
        result = await conn.execute("UPDATE scam_reports SET status='rejected',reviewed_by=$2,reviewed_at=now() WHERE id=$1 AND status='pending'", rid, c.from_user.id)
    if not result.endswith("1"):
        return await c.answer("Жалоба уже обработана или не найдена", show_alert=True)
    await db.log_event(c.from_user.id, "scam_report_rejected", "scam_report", str(rid))
    async with db.pool.acquire() as conn:
        reporter_id = await conn.fetchval("SELECT reporter_id FROM scam_reports WHERE id=$1", rid)
    try:
        await bot.send_message(reporter_id, f"❌ Ваша жалоба #{rid} отклонена модератором. Запись не добавлена в базу.")
    except Exception:
        log.info("Could not notify reporter for rejected report %s", rid)
    await c.message.edit_reply_markup(reply_markup=None)
    await c.answer("Отклонено")
    await c.message.answer(f"❌ Жалоба #{rid} отклонена. В поиске она не появится.")

@dp.message(F.text.regexp(r"^@?[A-Za-z0-9_]{5,32}$"))
async def scam_plain_username(m: Message):
    # Convenience lookup only when no other FSM flow is active.
    await scam_lookup(m, m.text)




async def process_chat_join(chat_id: int, member):
    username = (member.username or "").strip().lstrip("@").lower()
    async with db.pool.acquire() as conn:
        connected = await conn.fetchval(
            "SELECT EXISTS(SELECT 1 FROM channels WHERE chat_id=$1 AND active=TRUE)",
            chat_id
        )
        if not connected:
            log.info("clone_monitor: chat is not connected chat_id=%s", chat_id)
            return
        known_members = await conn.fetch(
            """SELECT user_id, username, first_name
               FROM chat_seen_members
               WHERE chat_id=$1 AND user_id<>$2 AND username IS NOT NULL AND username<>''""",
            chat_id, member.id
        )
    import difflib
    matches = []
    if username:
        for known_member in known_members:
            known = (known_member["username"] or "").strip().lstrip("@").lower()
            ratio = difflib.SequenceMatcher(None, username, known).ratio()
            near_match = min(len(username), len(known)) >= 6 and abs(len(username)-len(known)) <= 1 and ratio >= 0.85
            if username == known or ratio >= 0.90 or near_match:
                matches.append((known_member, ratio))
    async with db.pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO chat_seen_members(chat_id,user_id,username,first_name)
               VALUES($1,$2,$3,$4)
               ON CONFLICT(chat_id,user_id) DO UPDATE SET
                 username=EXCLUDED.username, first_name=EXCLUDED.first_name, last_seen_at=now()""",
            chat_id, member.id, username or None, member.first_name
        )
    log.info("clone_monitor: joined chat_id=%s user_id=%s username=%s known=%s matches=%s",
             chat_id, member.id, username or "<none>", len(known_members), len(matches))
    if not matches:
        return
    matches.sort(key=lambda item:item[1], reverse=True)
    known_member, ratio = matches[0]
    async with db.pool.acquire() as conn:
        inserted = await conn.fetchval(
            """INSERT INTO chat_clone_alerts(chat_id,new_user_id,similar_user_id)
               VALUES($1,$2,$3) ON CONFLICT DO NOTHING RETURNING new_user_id""",
            chat_id, member.id, known_member["user_id"]
        )
    if not inserted:
        log.info("clone_monitor: duplicate alert suppressed chat_id=%s new_user=%s", chat_id, member.id)
        return
    new_name = html.escape(member.full_name or "Новый участник")
    known_name = html.escape(known_member["first_name"] or known_member["username"])
    new_link = f'<a href="tg://user?id={member.id}">{new_name}</a>'
    known_link = f'<a href="tg://user?id={known_member["user_id"]}">{known_name}</a>'
    similarity = "точное совпадение username" if username == (known_member["username"] or "").lower() else f"сходство username: {round(ratio*100,1)}%"
    try:
        await bot.send_message(
            chat_id,
            "⚠️ <b>Обнаружен возможный клон аккаунта</b>\n"
            f"Новый участник: {new_link} (@{html.escape(username)})\n"
            f"Похож на участника чата: {known_link} (@{html.escape(known_member['username'])})\n"
            f"{similarity}. Это сигнал для проверки, а не доказательство связи аккаунтов.",
            disable_web_page_preview=True
        )
    except Exception:
        log.exception("clone_monitor: alert send failed chat_id=%s", chat_id)


async def chat_history_middleware(handler, event: Message, data: dict):
    # Собираем историю участников по сообщениям в подключённых группах,
    # не перехватывая и не меняя обработку самих сообщений.
    user = getattr(event, "from_user", None)
    if (
        event.chat.type in ("group", "supergroup")
        and user is not None
        and not user.is_bot
        and db.pool is not None
    ):
        try:
            async with db.pool.acquire() as conn:
                connected = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM channels WHERE chat_id=$1 AND active=TRUE)",
                    event.chat.id
                )
                known = await conn.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM chat_seen_members WHERE chat_id=$1 AND user_id=$2)",
                    event.chat.id, user.id
                ) if connected else False
                if connected and known:
                    await conn.execute(
                        """UPDATE chat_seen_members
                           SET username=$3, first_name=$4, last_seen_at=now()
                           WHERE chat_id=$1 AND user_id=$2""",
                        event.chat.id, user.id, user.username, user.first_name
                    )
            if connected and not known:
                # Если событие вступления не дошло, первое сообщение всё равно
                # добавит участника в историю и проверит похожие username.
                await process_chat_join(event.chat.id, user)
        except Exception:
            log.exception("clone_monitor: failed to collect chat member chat_id=%s user_id=%s",
                          event.chat.id, user.id)
    return await handler(event, data)


dp.message.outer_middleware(chat_history_middleware)


@dp.chat_member()
async def chat_member_clone_monitor(event: ChatMemberUpdated):
    old_status = event.old_chat_member.status
    new_status = event.new_chat_member.status
    user = event.new_chat_member.user
    joined = new_status in ("member", "administrator", "creator") or (
        new_status == "restricted" and getattr(event.new_chat_member, "is_member", False)
    )
    was_out = old_status in ("left", "kicked") or (
        old_status == "restricted" and not getattr(event.old_chat_member, "is_member", False)
    )
    log.info("chat_member update chat_id=%s user_id=%s old=%s new=%s",
             event.chat.id, user.id, old_status, new_status)
    if joined and was_out and event.chat.type in ("group", "supergroup"):
        await process_chat_join(event.chat.id, user)
    await moderation_member_handler(event)


@dp.message(F.text.in_({
    '✉️ Новая рассылка', '⏱ Мои рассылки', '📡 Каналы', '👤 Профиль', '🛡 SCAM BASE',
    '🧩 Шаблоны', 'ℹ️ Помощь', '🏠 Главное меню', '➕ Подключить канал', '🤝 Сделки',
    '📊 Статистика', '📥 Экспорт Excel', '🧾 Журнал действий', '👥 Управление доступом'
}))
async def persistent_menu_router(m: Message, state: FSMContext):
    # Не перехватываем ввод, ожидаемый активным сценарием.
    if await state.get_state():
        return
    if not await guard(m):
        return
    routes = {
        '✉️ Новая рассылка': ('newcamp', 'Создание новой рассылки'),
        '⏱ Мои рассылки': ('campaigns', 'Ваши рассылки'),
        '📡 Каналы': ('channels', 'Подключённые каналы'),
        '👤 Профиль': ('profile', 'Личный кабинет'),
        '🛡 SCAM BASE': ('scaminfo', 'UTRONIX SCAM BASE'),
        '🧩 Шаблоны': ('templates', 'Шаблоны рассылок'),
        'ℹ️ Помощь': ('help', 'Помощь'),
        '➕ Подключить канал': ('addch', 'Подключение канала'),
        '📊 Статистика': ('stats', 'Общая статистика'),
        '📥 Экспорт Excel': ('export_xlsx', 'Экспорт отчёта'),
        '🧾 Журнал действий': ('audit', 'Журнал действий'),
        '👥 Управление доступом': ('access_list', 'Управление доступом'),
        '🤝 Сделки': ('deals:home', 'Сделки'),
    }
    if m.text == '🏠 Главное меню':
        await m.answer('Главное меню:', reply_markup=await main_kb(m.from_user.id))
        return
    callback, label = routes[m.text]
    if callback in {'addch', 'stats', 'audit', 'access_list'} and not await db.is_admin(m.from_user.id):
        return await m.answer('Этот раздел доступен только администратору.')
    await m.answer(
        f'<b>{label}</b>\nНажмите кнопку ниже, чтобы открыть раздел:',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=callback)],
            [InlineKeyboardButton(text='🏠 Главное меню', callback_data='home')]
        ])
    )



# Единая страховка для любых inline-кнопок: устаревшие/неизвестные callback_data
# не должны оставлять Telegram-кнопку в вечном состоянии загрузки.
@dp.callback_query()
async def unknown_callback(c: CallbackQuery):
    log.warning("Unhandled callback: user_id=%s data=%r", c.from_user.id, c.data)
    await c.answer("Эта кнопка устарела. Откройте меню заново через /start.", show_alert=True)


@dp.errors()
async def global_error_handler(event: ErrorEvent):
    exc = event.exception
    log.error(
        "Unhandled Telegram update error: %s",
        exc,
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    update = event.update
    callback = getattr(update, "callback_query", None)
    if callback:
        try:
            await callback.answer("Не удалось выполнить действие. Ошибка записана в лог.", show_alert=True)
        except Exception:
            pass
    else:
        message = getattr(update, "message", None)
        if message:
            try:
                await message.answer("Не удалось выполнить действие. Попробуйте ещё раз или отправьте /start.")
            except Exception:
                pass
    return True


async def deliver(campaign, scheduled_at):
    async with db.pool.acquire() as conn:
        channels = await conn.fetch(
            'SELECT cc.chat_id FROM campaign_channels cc JOIN channels ch USING(chat_id) WHERE cc.campaign_id=$1 AND ch.active=TRUE',
            campaign['id']
        )
        owner_id = await conn.fetchval('SELECT owner_user_id FROM campaigns WHERE id=$1', campaign['id'])
    failed_items = []
    for row in channels:
        chat_id = row['chat_id']
        async with db.pool.acquire() as conn:
            exists = await conn.fetchval(
                'SELECT EXISTS(SELECT 1 FROM deliveries WHERE campaign_id=$1 AND chat_id=$2 AND scheduled_at=$3)',
                campaign['id'], chat_id, scheduled_at
            )
            if exists:
                continue
            await conn.execute(
                "INSERT INTO deliveries(campaign_id,chat_id,scheduled_at,status) VALUES($1,$2,$3,'failed') ON CONFLICT DO NOTHING",
                campaign['id'], chat_id, scheduled_at
            )
        status = 'sent'
        error = None
        for attempt in range(3):
            try:
                await bot.copy_message(
                    chat_id=chat_id,
                    from_chat_id=campaign['source_chat_id'],
                    message_id=campaign['source_message_id']
                )
                status = 'sent'
                error = None
                break
            except TelegramRetryAfter as exc:
                error = str(exc)[:500]
                if attempt < 2:
                    await asyncio.sleep(min(float(exc.retry_after) + 1, 60))
                else:
                    status = 'failed'
            except TelegramNetworkError as exc:
                error = str(exc)[:500]
                if attempt < 2:
                    await asyncio.sleep(2 ** (attempt + 1))
                else:
                    status = 'failed'
            except (TelegramForbiddenError, TelegramBadRequest) as exc:
                status = 'failed'
                error = str(exc)[:500]
                if isinstance(exc, TelegramForbiddenError):
                    async with db.pool.acquire() as conn:
                        await conn.execute('UPDATE channels SET active=FALSE WHERE chat_id=$1', chat_id)
                break
            except Exception as exc:
                status = 'failed'
                error = str(exc)[:500]
                break
        async with db.pool.acquire() as conn:
            await conn.execute(
                "UPDATE deliveries SET status=$4,error=$5,sent_at=CASE WHEN $4='sent' THEN now() ELSE NULL END WHERE campaign_id=$1 AND chat_id=$2 AND scheduled_at=$3",
                campaign['id'], chat_id, scheduled_at, status, error
            )
        if status == 'failed':
            failed_items.append((chat_id, error or 'Неизвестная ошибка'))
            await db.log_event(None, 'delivery_failed', 'campaign', str(campaign['id']),
                               {'chat_id': chat_id, 'error': error or 'unknown'})
        await asyncio.sleep(SEND_DELAY)
    if failed_items and owner_id:
        lines = [f'⚠️ <b>Проблемы при публикации рассылки #{campaign["id"]} — {html.escape(campaign["title"])}</b>',
                 f'Не удалось отправить в каналов: {len(failed_items)}']
        for chat_id, error in failed_items[:8]:
            lines.append(f'• <code>{chat_id}</code>: {html.escape(error[:180])}')
        if len(failed_items) > 8:
            lines.append(f'И ещё ошибок: {len(failed_items) - 8}')
        try:
            await bot.send_message(owner_id, '\n'.join(lines))
        except Exception:
            log.exception('delivery failure notification failed for owner %s', owner_id)


async def scheduler():
    while True:
        try:
            now=datetime.now(timezone.utc)
            async with db.pool.acquire() as conn:
                due=await conn.fetch("SELECT * FROM campaigns WHERE status='active' AND next_run_at <= $1 ORDER BY next_run_at LIMIT 20",now)
            for camp in due:
                # Claim this run by advancing next_run_at before network I/O; unique delivery keys prevent duplicates.
                scheduled=camp['next_run_at']
                next_at=scheduled+timedelta(seconds=camp['interval_seconds'])
                async with db.pool.acquire() as conn:
                    if camp['ends_at'] <= now or scheduled >= camp['ends_at']:
                        await conn.execute("UPDATE campaigns SET status='completed' WHERE id=$1",camp['id']); continue
                    updated=await conn.execute("UPDATE campaigns SET next_run_at=$2,last_run_at=$3 WHERE id=$1 AND status='active' AND next_run_at=$4",camp['id'],next_at,now,scheduled)
                if updated.endswith('1'):
                    await deliver(camp,scheduled)
                    async with db.pool.acquire() as conn:
                        await conn.execute("UPDATE campaigns SET status='completed' WHERE id=$1 AND ends_at <= now()",camp['id'])
        except Exception:
            log.exception('scheduler iteration failed')
        await asyncio.sleep(5)

async def run():
    await db.init(os.environ['DATABASE_URL'])
    ids=[int(x.strip()) for x in os.getenv('ADMIN_IDS','').split(',') if x.strip()]
    await db.add_env_admins(ids)
    await setup_deals(db)
    asyncio.create_task(scheduler())
    asyncio.create_task(payment_watcher())
    asyncio.create_task(watch_deal_payments(
        bot, db,
        lambda: ton_transactions(DEALS_TON_WALLET),
        lambda value: ton_destination_matches(value, DEALS_TON_WALLET),
        extract_ton_comment, DEALS_TON_WALLET
    ))
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())

if __name__ == '__main__': asyncio.run(run())
