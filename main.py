import asyncio
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ContentType, ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiohttp import web
from dotenv import load_dotenv

load_dotenv()

# =========================
# ENV / НАСТРОЙКИ
# =========================

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()

ADMIN_IDS_RAW = os.getenv("ADMIN_IDS", "1006347767").replace(" ", "")
ADMIN_IDS = {int(x) for x in ADMIN_IDS_RAW.split(",") if x}

# Ссылка, которую бот выдаёт только после подтверждения чека админом
CHANNEL_INVITE_LINK = os.getenv(
    "CHANNEL_INVITE_LINK",
    "https://t.me/+-oQSSyAoyh4yMDVi",
).strip()

# Необязательно: если укажешь CHANNEL_ID и бот будет админом канала,
# можно будет удалять пользователей после окончания подписки.
CHANNEL_ID_RAW = os.getenv("CHANNEL_ID", "").strip()
CHANNEL_ID = int(CHANNEL_ID_RAW) if CHANNEL_ID_RAW else None

CARD_NUMBER = os.getenv("CARD_NUMBER", "0000 0000 0000 0000")
CARD_HOLDER = os.getenv("CARD_HOLDER", "Ксения Н.")
YOOMONEY_WALLET = os.getenv("YOOMONEY_WALLET", "4100119521518134")
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@username")
SUPPORT_USER_ID = int(os.getenv("SUPPORT_USER_ID", "1006347767"))
CLUB_NAME = os.getenv("CLUB_NAME", "Своя среди своих")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)
DB_PATH = os.path.join(DATA_DIR, "club_bot.sqlite3")

PORT = int(os.getenv("PORT", "8080"))

# Ночной режим:
# с NIGHT_START до NIGHT_END бот выдаёт ссылку сразу после получения чека,
# а админ проверяет чек утром.
NIGHT_AUTO_ACCESS = os.getenv("NIGHT_AUTO_ACCESS", "true").strip().lower() in {"1", "true", "yes", "y", "on"}
NIGHT_START = int(os.getenv("NIGHT_START", "22"))
NIGHT_END = int(os.getenv("NIGHT_END", "9"))
LOCAL_UTC_OFFSET = int(os.getenv("LOCAL_UTC_OFFSET", "5"))

# Антифрод:
# MAX_ORDERS_PER_DAY — максимум заявок от одного пользователя за 24 часа.
# MAX_REJECTS_BEFORE_BLOCK — сколько отклонённых чеков допускается до блокировки.
# MAX_NIGHT_AUTO_PER_USER — сколько раз одному пользователю можно получить ночной автодоступ.
MAX_ORDERS_PER_DAY = int(os.getenv("MAX_ORDERS_PER_DAY", "5"))
MAX_REJECTS_BEFORE_BLOCK = int(os.getenv("MAX_REJECTS_BEFORE_BLOCK", "2"))
MAX_NIGHT_AUTO_PER_USER = int(os.getenv("MAX_NIGHT_AUTO_PER_USER", "1"))

if not BOT_TOKEN:
    raise RuntimeError("Заполните BOT_TOKEN в .env или Railway Variables")

if not ADMIN_IDS:
    raise RuntimeError("Заполните ADMIN_IDS в .env или Railway Variables")

if not CHANNEL_INVITE_LINK:
    raise RuntimeError("Заполните CHANNEL_INVITE_LINK в .env или Railway Variables")

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)

dp = Dispatcher()
router = Router()
dp.include_router(router)


# =========================
# ТАРИФЫ
# =========================

TARIFFS = {
    "month": {
        "title": "🤍 Попробовать",
        "period_text": "1 месяц",
        "price": 499,
        "days": 30,
        "description": "Для тех, кто хочет заглянуть внутрь и понять, насколько это твоё.",
    },
    "three_months": {
        "title": "🌿 Погрузиться",
        "period_text": "3 месяца",
        "price": 699,
        "days": 90,
        "description": "Выгодный вариант для тех, кто знает, что поддержка и красота нужны не разово, а каждый день.",
    },
    "forever": {
        "title": "✨ Остаться навсегда",
        "period_text": "Навсегда",
        "price": 999,
        "days": None,
        "description": "Один раз — и доступ ко всему, что было и что будет появляться в клубе.",
    },
}


# =========================
# ВРЕМЯ / БД
# =========================

def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def dt_to_str(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def str_to_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value)


def now_local() -> datetime:
    """Локальное время для ночного режима. По умолчанию UTC+5."""
    return datetime.now(timezone(timedelta(hours=LOCAL_UTC_OFFSET)))


def is_night_auto_access_now() -> bool:
    """Проверяет, включён ли сейчас ночной автодоступ."""
    if not NIGHT_AUTO_ACCESS:
        return False

    hour = now_local().hour

    if NIGHT_START == NIGHT_END:
        return True

    if NIGHT_START < NIGHT_END:
        return NIGHT_START <= hour < NIGHT_END

    # Например: 22:00–09:00
    return hour >= NIGHT_START or hour < NIGHT_END


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    """Добавляет колонку в SQLite-таблицу, если её ещё нет."""
    columns = [row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    with db() as conn:
        conn.execute("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            created_at TEXT NOT NULL
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            tariff_key TEXT NOT NULL,
            amount INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'waiting_receipt',
            receipt_file_id TEXT,
            receipt_type TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """)

        # Миграции для старых баз
        ensure_column(conn, "orders", "receipt_unique_id", "TEXT")
        ensure_column(conn, "orders", "fraud_note", "TEXT")
        ensure_column(conn, "orders", "auto_access", "INTEGER NOT NULL DEFAULT 0")

        conn.execute("""
        CREATE TABLE IF NOT EXISTS subscriptions (
            user_id INTEGER PRIMARY KEY,
            tariff_key TEXT NOT NULL,
            status TEXT NOT NULL,
            started_at TEXT NOT NULL,
            expires_at TEXT,
            invite_link TEXT,
            reminded_3_days INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY(user_id) REFERENCES users(user_id)
        )
        """)

        conn.execute("""
        CREATE TABLE IF NOT EXISTS fraud_users (
            user_id INTEGER PRIMARY KEY,
            rejected_count INTEGER NOT NULL DEFAULT 0,
            duplicate_receipts INTEGER NOT NULL DEFAULT 0,
            night_auto_count INTEGER NOT NULL DEFAULT 0,
            is_blocked INTEGER NOT NULL DEFAULT 0,
            reason TEXT,
            updated_at TEXT NOT NULL
        )
        """)


def upsert_user(message: Message) -> None:
    user = message.from_user
    if not user:
        return

    with db() as conn:
        conn.execute("""
        INSERT INTO users (user_id, username, first_name, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username=excluded.username,
            first_name=excluded.first_name
        """, (
            user.id,
            user.username,
            user.first_name,
            dt_to_str(now_utc()),
        ))



def get_user_orders_count_24h(user_id: int) -> int:
    since = dt_to_str(now_utc() - timedelta(days=1))
    with db() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE user_id=? AND created_at>=?",
            (user_id, since),
        ).fetchone()["c"]


def get_rejected_count(user_id: int) -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT rejected_count FROM fraud_users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if row:
            return int(row["rejected_count"])

        return conn.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE user_id=? AND status='rejected'",
            (user_id,),
        ).fetchone()["c"]


def get_night_auto_count(user_id: int) -> int:
    with db() as conn:
        row = conn.execute(
            "SELECT night_auto_count FROM fraud_users WHERE user_id=?",
            (user_id,),
        ).fetchone()
        if row:
            return int(row["night_auto_count"])

        return conn.execute(
            "SELECT COUNT(*) AS c FROM orders WHERE user_id=? AND auto_access=1",
            (user_id,),
        ).fetchone()["c"]


def is_user_blocked(user_id: int) -> tuple[bool, str]:
    with db() as conn:
        row = conn.execute(
            "SELECT is_blocked, reason FROM fraud_users WHERE user_id=?",
            (user_id,),
        ).fetchone()

    if not row:
        return False, ""

    return bool(row["is_blocked"]), row["reason"] or ""


def get_duplicate_receipt_order(receipt_unique_id: str, current_order_id: int) -> Optional[sqlite3.Row]:
    if not receipt_unique_id:
        return None

    with db() as conn:
        return conn.execute("""
        SELECT * FROM orders
        WHERE receipt_unique_id=? AND id<>?
        ORDER BY id DESC
        LIMIT 1
        """, (receipt_unique_id, current_order_id)).fetchone()


def set_order_receipt_unique_id(order_id: int, receipt_unique_id: str, fraud_note: Optional[str] = None) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE orders SET receipt_unique_id=?, fraud_note=? WHERE id=?",
            (receipt_unique_id, fraud_note, order_id),
        )


def set_order_auto_access(order_id: int, value: bool = True) -> None:
    with db() as conn:
        conn.execute(
            "UPDATE orders SET auto_access=? WHERE id=?",
            (1 if value else 0, order_id),
        )


def ensure_fraud_user(user_id: int) -> None:
    with db() as conn:
        conn.execute("""
        INSERT INTO fraud_users (user_id, rejected_count, duplicate_receipts, night_auto_count, is_blocked, reason, updated_at)
        VALUES (?, 0, 0, 0, 0, NULL, ?)
        ON CONFLICT(user_id) DO NOTHING
        """, (user_id, dt_to_str(now_utc())))


def increment_rejected_count(user_id: int, reason: str) -> int:
    ensure_fraud_user(user_id)

    with db() as conn:
        conn.execute("""
        UPDATE fraud_users
        SET rejected_count=rejected_count+1,
            reason=?,
            updated_at=?
        WHERE user_id=?
        """, (reason, dt_to_str(now_utc()), user_id))

        rejected_count = conn.execute(
            "SELECT rejected_count FROM fraud_users WHERE user_id=?",
            (user_id,),
        ).fetchone()["rejected_count"]

        if rejected_count >= MAX_REJECTS_BEFORE_BLOCK:
            conn.execute("""
            UPDATE fraud_users
            SET is_blocked=1,
                reason=?,
                updated_at=?
            WHERE user_id=?
            """, (
                f"Автоблокировка: {rejected_count} отклонённых чеков",
                dt_to_str(now_utc()),
                user_id,
            ))

    return int(rejected_count)


def increment_duplicate_receipt(user_id: int, reason: str) -> None:
    ensure_fraud_user(user_id)

    with db() as conn:
        conn.execute("""
        UPDATE fraud_users
        SET duplicate_receipts=duplicate_receipts+1,
            reason=?,
            updated_at=?
        WHERE user_id=?
        """, (reason, dt_to_str(now_utc()), user_id))


def increment_night_auto_count(user_id: int) -> None:
    ensure_fraud_user(user_id)

    with db() as conn:
        conn.execute("""
        UPDATE fraud_users
        SET night_auto_count=night_auto_count+1,
            updated_at=?
        WHERE user_id=?
        """, (dt_to_str(now_utc()), user_id))


def block_user(user_id: int, reason: str) -> None:
    ensure_fraud_user(user_id)

    with db() as conn:
        conn.execute("""
        UPDATE fraud_users
        SET is_blocked=1,
            reason=?,
            updated_at=?
        WHERE user_id=?
        """, (reason, dt_to_str(now_utc()), user_id))


def unblock_user(user_id: int) -> None:
    ensure_fraud_user(user_id)

    with db() as conn:
        conn.execute("""
        UPDATE fraud_users
        SET is_blocked=0,
            reason=NULL,
            updated_at=?
        WHERE user_id=?
        """, (dt_to_str(now_utc()), user_id))


def can_create_order(user_id: int) -> tuple[bool, str]:
    blocked, reason = is_user_blocked(user_id)
    if blocked:
        return False, f"Аккаунт заблокирован антифродом. Причина: {reason}"

    orders_24h = get_user_orders_count_24h(user_id)
    if orders_24h >= MAX_ORDERS_PER_DAY:
        return False, (
            "Слишком много заявок за последние 24 часа. "
            "Попробуй позже или напиши Ксюше."
        )

    return True, ""


def can_night_auto_access(user_id: int) -> tuple[bool, str]:
    blocked, reason = is_user_blocked(user_id)
    if blocked:
        return False, f"пользователь заблокирован: {reason}"

    rejected_count = get_rejected_count(user_id)
    if rejected_count > 0:
        return False, f"есть отклонённые чеки: {rejected_count}"

    night_count = get_night_auto_count(user_id)
    if night_count >= MAX_NIGHT_AUTO_PER_USER:
        return False, "лимит ночного автодоступа уже использован"

    with db() as conn:
        pending_night = conn.execute("""
        SELECT COUNT(*) AS c FROM orders
        WHERE user_id=? AND status='night_auto_access'
        """, (user_id,)).fetchone()["c"]

    if pending_night > 0:
        return False, "у пользователя уже есть ночной автодоступ на проверке"

    return True, ""


def create_order(user_id: int, tariff_key: str) -> int:
    tariff = TARIFFS[tariff_key]
    created = dt_to_str(now_utc())

    with db() as conn:
        cur = conn.execute("""
        INSERT INTO orders (user_id, tariff_key, amount, status, created_at, updated_at)
        VALUES (?, ?, ?, 'waiting_receipt', ?, ?)
        """, (
            user_id,
            tariff_key,
            tariff["price"],
            created,
            created,
        ))
        return int(cur.lastrowid)


def get_last_waiting_order(user_id: int) -> Optional[sqlite3.Row]:
    with db() as conn:
        return conn.execute("""
        SELECT * FROM orders
        WHERE user_id=? AND status='waiting_receipt'
        ORDER BY id DESC
        LIMIT 1
        """, (user_id,)).fetchone()


def get_order(order_id: int) -> Optional[sqlite3.Row]:
    with db() as conn:
        return conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()


def set_order_receipt(order_id: int, file_id: str, receipt_type: str) -> None:
    with db() as conn:
        conn.execute("""
        UPDATE orders
        SET receipt_file_id=?, receipt_type=?, status='pending_admin', updated_at=?
        WHERE id=?
        """, (
            file_id,
            receipt_type,
            dt_to_str(now_utc()),
            order_id,
        ))


def set_order_status(order_id: int, status: str) -> None:
    with db() as conn:
        conn.execute("""
        UPDATE orders
        SET status=?, updated_at=?
        WHERE id=?
        """, (
            status,
            dt_to_str(now_utc()),
            order_id,
        ))


def activate_subscription(user_id: int, tariff_key: str, invite_link: str) -> None:
    tariff = TARIFFS[tariff_key]
    started = now_utc()
    expires_at = None

    if tariff["days"] is not None:
        expires_at = started + timedelta(days=tariff["days"])

    with db() as conn:
        conn.execute("""
        INSERT INTO subscriptions (user_id, tariff_key, status, started_at, expires_at, invite_link, reminded_3_days)
        VALUES (?, ?, 'active', ?, ?, ?, 0)
        ON CONFLICT(user_id) DO UPDATE SET
            tariff_key=excluded.tariff_key,
            status='active',
            started_at=excluded.started_at,
            expires_at=excluded.expires_at,
            invite_link=excluded.invite_link,
            reminded_3_days=0
        """, (
            user_id,
            tariff_key,
            dt_to_str(started),
            dt_to_str(expires_at),
            invite_link,
        ))


def deactivate_subscription(user_id: int, status: str = "revoked") -> None:
    """Закрывает подписку в базе."""
    with db() as conn:
        conn.execute(
            "UPDATE subscriptions SET status=? WHERE user_id=?",
            (status, user_id),
        )


# =========================
# КНОПКИ
# =========================

def main_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="🕊 О клубе", callback_data="about")
    kb.button(text="💄 Что внутри", callback_data="inside")
    kb.button(text="🎯 Для кого", callback_data="for_whom")
    kb.button(text="💳 Тарифы", callback_data="tariffs")
    kb.button(text="🤍 Вступить", callback_data="join")

    kb.button(
        text="💌 Связаться с Ксюшей",
        url=f"tg://user?id={SUPPORT_USER_ID}",
    )

    kb.adjust(1)
    return kb.as_markup()


def back_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="💳 Выбрать тариф", callback_data="tariffs")
    kb.button(text="⬅️ Главное меню", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()


def tariffs_menu() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()

    for key, tariff in TARIFFS.items():
        kb.button(
            text=f'{tariff["title"]} — {tariff["period_text"]} / {tariff["price"]}₽',
            callback_data=f"tariff:{key}",
        )

    kb.button(text="⬅️ Главное меню", callback_data="menu")
    kb.adjust(1)
    return kb.as_markup()


def payment_menu(order_id: int, tariff_key: str, user_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(
        text="💳 Оплатить через ЮMoney",
        url=build_yoomoney_payment_url(order_id, tariff_key, user_id),
    )
    kb.button(text="📎 Я оплатила, отправить чек", callback_data=f"send_receipt:{order_id}")
    kb.button(text="⬅️ К тарифам", callback_data="tariffs")
    kb.adjust(1)
    return kb.as_markup()


def admin_order_menu(order_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Чек правильный, выдать ссылку", callback_data=f"admin_confirm:{order_id}")
    kb.button(text="❌ Чек неверный, отклонить", callback_data=f"admin_reject:{order_id}")
    kb.adjust(1)
    return kb.as_markup()


def build_yoomoney_payment_url(order_id: int, tariff_key: str, user_id: int) -> str:
    """
    Формирует ссылку на оплату через ЮMoney.

    Важно:
    - receiver — номер кошелька ЮMoney;
    - sum — сумма тарифа;
    - label — метка платежа, чтобы админ видел номер заявки;
    - paymentType=AC — оплата банковской картой.
    """
    tariff = TARIFFS[tariff_key]
    params = {
        "receiver": YOOMONEY_WALLET,
        "quickpay-form": "shop",
        "targets": f"Оплата доступа в клуб. Заявка #{order_id}",
        "paymentType": "AC",
        "sum": str(tariff["price"]),
        "label": f"club_order_{order_id}_user_{user_id}",
        "successURL": "https://t.me/",
    }
    return "https://yoomoney.ru/quickpay/confirm.xml?" + urlencode(params)


async def send_access_link_to_user(
    user_id: int,
    order_id: int,
    tariff_key: str,
    night_auto: bool = False,
) -> None:
    """Активирует подписку и отправляет пользователю ссылку на канал."""
    tariff = TARIFFS[tariff_key]
    activate_subscription(user_id, tariff_key, CHANNEL_INVITE_LINK)

    if night_auto:
        text = (
            "🌙 <b>Чек получен, ночной автодоступ включён.</b>\n\n"
            f"Добро пожаловать в закрытый клуб «{CLUB_NAME}»!\n\n"
            f"<b>Тариф:</b> {tariff['title']} — {tariff['period_text']}\n\n"
            "Вот ссылка для входа в закрытый канал:\n"
            f"{CHANNEL_INVITE_LINK}\n\n"
            "Утром админ дополнительно проверит чек. "
            "Если чек окажется неверным, доступ будет закрыт.\n\n"
            "Пожалуйста, не передавай ссылку другим людям 🕊"
        )
    else:
        text = (
            "✅ Оплата подтверждена 🤍\n\n"
            f"Добро пожаловать в закрытый клуб «{CLUB_NAME}»!\n\n"
            f"<b>Тариф:</b> {tariff['title']} — {tariff['period_text']}\n\n"
            "Вот ссылка для входа в закрытый канал:\n"
            f"{CHANNEL_INVITE_LINK}\n\n"
            "Пожалуйста, не передавай ссылку другим людям 🕊"
        )

    await bot.send_message(user_id, text)


# =========================
# МЕНЮ / ПРОДАЖНЫЕ ЭКРАНЫ
# =========================

async def send_main_menu(target: Message | CallbackQuery) -> None:
    text = (
        "🕊 <b>ЗАКРЫТЫЙ КЛУБ «СВОЯ СРЕДИ СВОИХ»</b>\n\n"
        "Привет, родная! Я Ксюша — многомама, визажист и тот самый человек, "
        "который не верит в «идеальное материнство», но верит в живых, "
        "настоящих и красивых женщин.\n\n"
        "Этот клуб — моё личное пространство, куда я пускаю только тех, "
        "кому правда важнее глянца.\n\n"
        "Здесь будет честная жизнь, быстрый макияж и огромная поддержка 🤍\n\n"
        "Выбери, что хочешь посмотреть:"
    )

    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=main_menu())
        await target.answer()
    else:
        await target.answer(text, reply_markup=main_menu())


@router.message(CommandStart())
async def start(message: Message):
    upsert_user(message)
    await send_main_menu(message)


@router.callback_query(F.data == "menu")
async def cb_menu(callback: CallbackQuery):
    await send_main_menu(callback)


@router.callback_query(F.data == "about")
async def cb_about(callback: CallbackQuery):
    text = (
        "🕊 <b>О клубе «Своя среди своих»</b>\n\n"
        "Этот канал — моё личное пространство, куда я пускаю только тех, "
        "кому правда важнее глянца.\n\n"
        "Здесь не будет постановочных кадров и «успешного успеха».\n\n"
        "<b>Будет:</b>\n"
        "— честная жизнь;\n"
        "— быстрый макияж;\n"
        "— поддержка;\n"
        "— живое общение;\n"
        "— атмосфера, где тебя не осудят.\n\n"
        "Это место для женщин, которые хотят оставаться собой даже в усталости, "
        "материнстве и обычных буднях 🤍"
    )
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@router.callback_query(F.data == "inside")
async def cb_inside(callback: CallbackQuery):
    text = (
        "💄 <b>Что тебя ждёт внутри:</b>\n\n"
        "<b>Эксклюзив, которого нет в моём блоге:</b>\n"
        "— личные эфиры «Красимся вместе»;\n"
        "— разборы ваших лиц;\n"
        "— советы под ваш тип внешности;\n"
        "— быстрые техники «пока ребёнок мультик смотрит»;\n"
        "— лайфхаки визажиста;\n"
        "— урок «Макияж за 5 минут»;\n"
        "— урок «Аптечная косметичка многомамы»;\n"
        "— урок «Стрелки, которые переживут детский утренник»;\n"
        "— разборы ваших фото и видео в кругу своих.\n\n"
        "<b>Честное материнство без прикрас:</b>\n"
        "— усталость, хаос, смех сквозь слёзы;\n"
        "— разговоры о выгорании;\n"
        "— поддержка без осуждения;\n"
        "— закрытый дневник семьи Мартьяновых.\n\n"
        "<b>Тёплое комьюнити:</b>\n"
        "— чат «Мамский остров»;\n"
        "— совместные челленджи;\n"
        "— скидки и приоритетная запись к Ксюше."
    )
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@router.callback_query(F.data == "for_whom")
async def cb_for_whom(callback: CallbackQuery):
    text = (
        "🎯 <b>Для кого этот клуб:</b>\n\n"
        "— Ты мама, которая устала и хочет вспомнить, что ты не только «мама», "
        "но и красивая женщина.\n\n"
        "— Ты хочешь научиться краситься легко, быстро и именно под своё лицо, "
        "а не по шаблонам из Pinterest.\n\n"
        "— Ты ценишь честность и живое общение, а не идеальных блогеров с картинки.\n\n"
        "— Тебе нужна поддержка и круг «своих», где никто не осудит за бардак дома "
        "и следы каши на футболке.\n\n"
        "Если ты узнала себя — тебе точно к нам 🤍"
    )
    await callback.message.edit_text(text, reply_markup=back_menu())
    await callback.answer()


@router.callback_query(F.data.in_({"join", "tariffs"}))
async def cb_tariffs(callback: CallbackQuery):
    text = (
        "💳 <b>Твой билет в клуб</b>\n\n"
        "Выбери свой формат доступа:\n\n"
        "🤍 <b>Попробовать</b>\n"
        "1 месяц — 499 рублей\n"
        "Для тех, кто хочет заглянуть внутрь и понять, насколько это твоё.\n\n"
        "🌿 <b>Погрузиться</b>\n"
        "3 месяца — 699 рублей\n"
        "Выгодный вариант для тех, кто знает, что поддержка и красота нужны "
        "не разово, а каждый день.\n\n"
        "✨ <b>Остаться навсегда</b>\n"
        "Навсегда — 999 рублей\n"
        "Один раз — и доступ ко всему, что было и что будет появляться в клубе."
    )
    await callback.message.edit_text(text, reply_markup=tariffs_menu())
    await callback.answer()


# =========================
# ОПЛАТА И ЧЕКИ
# =========================

@router.callback_query(F.data.startswith("tariff:"))
async def cb_tariff(callback: CallbackQuery):
    tariff_key = callback.data.split(":", 1)[1]

    if tariff_key not in TARIFFS:
        await callback.answer("Тариф не найден", show_alert=True)
        return

    user_id = callback.from_user.id

    allowed, reason = can_create_order(user_id)
    if not allowed:
        await callback.answer(reason, show_alert=True)
        return

    order_id = create_order(user_id, tariff_key)
    tariff = TARIFFS[tariff_key]

    text = (
        f"{tariff['title']}\n\n"
        f"<b>Доступ:</b> {tariff['period_text']}\n"
        f"<b>Стоимость:</b> {tariff['price']}₽\n\n"
        f"{tariff['description']}\n\n"
        "💳 <b>Оплата через ЮMoney:</b>\n"
        f"Кошелёк: <code>{YOOMONEY_WALLET}</code>\n"
        f"Сумма: <b>{tariff['price']}₽</b>\n\n"
        "Нажми кнопку <b>«Оплатить через ЮMoney»</b> ниже. "
        "После оплаты вернись в бот и отправь чек или скриншот перевода.\n\n"
        "Если удобнее перевести вручную, отправь оплату на кошелёк ЮMoney выше.\n\n"
        "⚠️ Днём ссылка выдаётся после проверки чека админом.\n"
        + (
            f"🌙 Ночью с {NIGHT_START}:00 до {NIGHT_END}:00 бот выдаёт доступ сразу после чека, "
            "а админ проверяет оплату утром.\n\n"
            if NIGHT_AUTO_ACCESS else
            "Сейчас ночной автодоступ отключён.\n\n"
        )
        + f"Номер заявки: <b>#{order_id}</b>"
    )

    await callback.message.edit_text(text, reply_markup=payment_menu(order_id, tariff_key, user_id))
    await callback.answer()


@router.callback_query(F.data.startswith("send_receipt:"))
async def cb_send_receipt(callback: CallbackQuery):
    order_id = int(callback.data.split(":", 1)[1])
    order = get_order(order_id)

    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    if order["user_id"] != callback.from_user.id:
        await callback.answer("Это не твоя заявка", show_alert=True)
        return

    if order["status"] != "waiting_receipt":
        await callback.answer("По этой заявке уже отправлен чек или она закрыта.", show_alert=True)
        return

    await callback.message.answer(
        "📎 Отправь чек или скриншот оплаты следующим сообщением.\n\n"
        f"Заявка: <b>#{order_id}</b>\n\n"
        "Можно отправить фото или документ."
    )
    await callback.answer()


@router.message(F.content_type.in_({ContentType.PHOTO, ContentType.DOCUMENT}))
async def receipt_handler(message: Message):
    upsert_user(message)

    if not message.from_user:
        return

    order = get_last_waiting_order(message.from_user.id)

    if not order:
        await message.answer(
            "Я не нашёл активную заявку на оплату.\n\n"
            "Сначала выбери тариф в меню.",
            reply_markup=tariffs_menu(),
        )
        return

    if message.photo:
        file_id = message.photo[-1].file_id
        receipt_unique_id = message.photo[-1].file_unique_id
        receipt_type = "photo"
    elif message.document:
        file_id = message.document.file_id
        receipt_unique_id = message.document.file_unique_id
        receipt_type = "document"
    else:
        await message.answer("Отправь чек фото или документом.")
        return

    set_order_receipt(order["id"], file_id, receipt_type)

    duplicate_order = get_duplicate_receipt_order(receipt_unique_id, order["id"])
    fraud_note = None

    if duplicate_order:
        fraud_note = f"⚠️ Повторный чек. Уже был в заявке #{duplicate_order['id']}."
        increment_duplicate_receipt(
            message.from_user.id,
            f"Повторный чек: заявка #{order['id']} повторяет чек из заявки #{duplicate_order['id']}",
        )

    set_order_receipt_unique_id(order["id"], receipt_unique_id, fraud_note)

    tariff = TARIFFS[order["tariff_key"]]
    user = message.from_user
    username = f"@{user.username}" if user.username else "без username"

    blocked, block_reason = is_user_blocked(user.id)
    if blocked:
        await message.answer(
            "Твой аккаунт заблокирован антифродом.\n\n"
            f"Причина: {block_reason}\n\n"
            f"Если это ошибка, напиши Ксюше: {SUPPORT_USERNAME}"
        )

    auto_access_sent = False

    night_denied_reason = ""

    if is_night_auto_access_now() and not blocked and not duplicate_order:
        allowed_night, night_denied_reason = can_night_auto_access(user.id)

        if allowed_night:
            try:
                await send_access_link_to_user(
                    user_id=user.id,
                    order_id=order["id"],
                    tariff_key=order["tariff_key"],
                    night_auto=True,
                )
                set_order_status(order["id"], "night_auto_access")
                set_order_auto_access(order["id"], True)
                increment_night_auto_count(user.id)
                auto_access_sent = True
            except Exception as e:
                logger.exception("Не удалось выдать ночной автодоступ пользователю %s: %s", user.id, e)
                set_order_status(order["id"], "pending_admin")
    elif duplicate_order:
        night_denied_reason = "повторный чек"
    elif blocked:
        night_denied_reason = f"пользователь заблокирован: {block_reason}"

    if auto_access_sent:
        admin_note = (
            "🌙 <b>НОЧНОЙ АВТОДОСТУП</b>\n"
            "Бот уже выдал пользователю ссылку после получения чека.\n\n"
            "Утром проверь чек:\n"
            "✅ если чек правильный — нажми подтверждение;\n"
            "❌ если чек неверный — нажми отклонение, доступ будет закрыт."
        )
    else:
        admin_note = (
            "Проверь чек. Если чек правильный — нажми ✅, "
            "и бот выдаст ссылку на канал."
        )

        if is_night_auto_access_now() and night_denied_reason:
            admin_note += f"\n\n🌙 Ночной автодоступ НЕ выдан: {night_denied_reason}."

    if fraud_note:
        admin_note += f"\n\n{fraud_note}"

    caption = (
        "🕊 <b>Новая заявка на вступление в клуб</b>\n\n"
        f"<b>Заявка:</b> #{order['id']}\n"
        f"<b>Пользователь:</b> {username}\n"
        f"<b>ID:</b> <code>{user.id}</code>\n"
        f"<b>Тариф:</b> {tariff['title']} — {tariff['period_text']}\n"
        f"<b>Сумма:</b> {tariff['price']}₽\n\n"
        f"{admin_note}"
    )

    for admin_id in ADMIN_IDS:
        try:
            if receipt_type == "photo":
                await bot.send_photo(
                    chat_id=admin_id,
                    photo=file_id,
                    caption=caption,
                    reply_markup=admin_order_menu(order["id"]),
                )
            else:
                await bot.send_document(
                    chat_id=admin_id,
                    document=file_id,
                    caption=caption,
                    reply_markup=admin_order_menu(order["id"]),
                )
        except Exception as e:
            logger.exception("Не удалось отправить заявку админу %s: %s", admin_id, e)

    if auto_access_sent:
        await message.answer(
            "Спасибо, чек получен 🤍\n\n"
            "Сейчас ночное время, поэтому бот уже отправил тебе ссылку в закрытый канал.\n\n"
            "Утром админ проверит чек. Если чек неверный, доступ будет закрыт."
        )
    else:
        if duplicate_order:
            await message.answer(
                "Чек получен, но система заметила, что такой чек уже отправляли раньше.\n\n"
                "Заявка отправлена админу на ручную проверку."
            )
        elif blocked:
            await message.answer(
                "Чек получен, но аккаунт находится в антифрод-блокировке.\n\n"
                "Заявка отправлена админу, но доступ автоматически не выдаётся."
            )
        else:
            await message.answer(
                "Спасибо, чек получен 🤍\n\n"
                "Сейчас админ проверит оплату. "
                "Если чек правильный, бот автоматически пришлёт тебе ссылку в закрытый канал."
            )


@router.callback_query(F.data.startswith("admin_confirm:"))
async def cb_admin_confirm(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет доступа", show_alert=True)
        return

    order_id = int(callback.data.split(":", 1)[1])
    order = get_order(order_id)

    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    if order["status"] == "paid":
        await callback.answer("Эта заявка уже подтверждена", show_alert=True)
        return

    if not order["receipt_file_id"]:
        await callback.answer(
            "Нельзя подтвердить: пользователь ещё не отправил чек.",
            show_alert=True,
        )
        return

    if order["status"] not in {"pending_admin", "night_auto_access"}:
        await callback.answer(
            f"Нельзя подтвердить заявку со статусом: {order['status']}",
            show_alert=True,
        )
        return

    user_id = int(order["user_id"])
    tariff_key = order["tariff_key"]
    tariff = TARIFFS[tariff_key]

    if order["status"] == "pending_admin":
        try:
            await send_access_link_to_user(
                user_id=user_id,
                order_id=order_id,
                tariff_key=tariff_key,
                night_auto=False,
            )
        except Exception as e:
            logger.exception("Не удалось отправить ссылку пользователю %s: %s", user_id, e)
            await callback.answer(
                "Чек правильный, но пользователю не удалось отправить сообщение.",
                show_alert=True,
            )
            return
    else:
        try:
            await bot.send_message(
                user_id,
                "✅ Админ подтвердил оплату. Доступ в клуб остаётся активным 🤍"
            )
        except Exception:
            pass

    set_order_status(order_id, "paid")

    await callback.message.edit_caption(
        caption=(
            "✅ <b>Чек подтверждён</b>\n\n"
            f"Заявка: #{order_id}\n"
            f"Пользователь ID: <code>{user_id}</code>\n"
            f"Тариф: {tariff['title']} — {tariff['period_text']}"
        )
    )
    await callback.answer("Подтверждено")


@router.callback_query(F.data.startswith("admin_reject:"))
async def cb_admin_reject(callback: CallbackQuery):
    if callback.from_user.id not in ADMIN_IDS:
        await callback.answer("Нет доступа", show_alert=True)
        return

    order_id = int(callback.data.split(":", 1)[1])
    order = get_order(order_id)

    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    if order["status"] == "paid":
        await callback.answer("Оплаченные заявки нельзя отклонить.", show_alert=True)
        return

    user_id = int(order["user_id"])
    had_night_access = order["status"] == "night_auto_access"

    set_order_status(order_id, "rejected")
    deactivate_subscription(user_id, "revoked")

    rejected_count = increment_rejected_count(user_id, f"Отклонена заявка #{order_id}")
    blocked_after_reject, block_reason = is_user_blocked(user_id)

    removed_from_channel = False

    if had_night_access and CHANNEL_ID is not None:
        try:
            # ban + unban = удалить пользователя из канала, но не заблокировать навсегда
            await bot.ban_chat_member(CHANNEL_ID, user_id)
            await bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)
            removed_from_channel = True
        except Exception as e:
            logger.warning("Не удалось удалить пользователя %s из канала: %s", user_id, e)

    try:
        if had_night_access:
            await bot.send_message(
                user_id,
                "❌ Оплату не удалось подтвердить.\n\n"
                "Ночной доступ закрыт. Если произошла ошибка, напиши Ксюше."
            )
        else:
            await bot.send_message(
                user_id,
                "❌ К сожалению, оплату не удалось подтвердить.\n\n"
                f"Проверь чек или напиши Ксюше: {SUPPORT_USERNAME}"
            )
    except Exception:
        pass

    if had_night_access:
        extra = (
            "\n\nПользователь удалён из канала автоматически."
            if removed_from_channel else
            "\n\n⚠️ CHANNEL_ID не указан или бот не смог удалить пользователя. Удали его из канала вручную."
        )
    else:
        extra = ""

    antifraud_extra = f"\n\nАнтифрод: отклонённых чеков у пользователя — {rejected_count}."
    if blocked_after_reject:
        antifraud_extra += f"\n⛔ Пользователь заблокирован: {block_reason}"

    await callback.message.edit_caption(
        caption=f"❌ <b>Заявка #{order_id} отклонена</b>{extra}{antifraud_extra}"
    )
    await callback.answer("Отклонено")


# =========================
# АДМИН-КОМАНДЫ
# =========================

@router.message(Command("admin"))
async def admin_panel(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Нет доступа.")
        return

    with db() as conn:
        orders = conn.execute("""
        SELECT * FROM orders
        ORDER BY id DESC
        LIMIT 10
        """).fetchall()

    if not orders:
        await message.answer("Заявок пока нет.")
        return

    lines = ["<b>Последние заявки:</b>\n"]

    for order in orders:
        tariff = TARIFFS.get(order["tariff_key"], {})
        lines.append(
            f"#{order['id']} — user <code>{order['user_id']}</code> — "
            f"{tariff.get('period_text', order['tariff_key'])} — "
            f"{order['amount']}₽ — <b>{order['status']}</b>"
        )

    await message.answer("\n".join(lines))



@router.message(Command("fraud"))
async def fraud_panel(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Нет доступа.")
        return

    with db() as conn:
        rows = conn.execute("""
        SELECT *
        FROM fraud_users
        WHERE is_blocked=1 OR rejected_count>0 OR duplicate_receipts>0 OR night_auto_count>0
        ORDER BY is_blocked DESC, rejected_count DESC, duplicate_receipts DESC, updated_at DESC
        LIMIT 20
        """).fetchall()

    if not rows:
        await message.answer("Антифрод: подозрительных пользователей пока нет.")
        return

    lines = ["🛡 <b>Антифрод</b>\n"]

    for row in rows:
        status = "⛔ blocked" if row["is_blocked"] else "⚠️ watch"
        lines.append(
            f"{status} — user <code>{row['user_id']}</code>\n"
            f"Отклонено: <b>{row['rejected_count']}</b>, "
            f"дубликаты чеков: <b>{row['duplicate_receipts']}</b>, "
            f"ночной доступ: <b>{row['night_auto_count']}</b>\n"
            f"Причина: {row['reason'] or '—'}\n"
        )

    await message.answer("\n".join(lines))


@router.message(Command("ban_user"))
async def ban_user_cmd(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Нет доступа.")
        return

    parts = message.text.split(maxsplit=2)

    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: <code>/ban_user 123456789 причина</code>")
        return

    user_id = int(parts[1])
    reason = parts[2] if len(parts) >= 3 else "Ручная блокировка админом"

    block_user(user_id, reason)
    await message.answer(f"⛔ Пользователь <code>{user_id}</code> заблокирован.\nПричина: {reason}")


@router.message(Command("unban_user"))
async def unban_user_cmd(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Нет доступа.")
        return

    parts = message.text.split(maxsplit=1)

    if len(parts) < 2 or not parts[1].isdigit():
        await message.answer("Использование: <code>/unban_user 123456789</code>")
        return

    user_id = int(parts[1])
    unblock_user(user_id)
    await message.answer(f"✅ Пользователь <code>{user_id}</code> разблокирован.")


@router.message(Command("stats"))
async def stats(message: Message):
    if message.from_user.id not in ADMIN_IDS:
        await message.answer("Нет доступа.")
        return

    with db() as conn:
        users_count = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        orders_count = conn.execute("SELECT COUNT(*) AS c FROM orders").fetchone()["c"]
        paid_count = conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status='paid'").fetchone()["c"]
        night_auto_count = conn.execute("SELECT COUNT(*) AS c FROM orders WHERE status='night_auto_access'").fetchone()["c"]
        blocked_count = conn.execute("SELECT COUNT(*) AS c FROM fraud_users WHERE is_blocked=1").fetchone()["c"]
        suspicious_count = conn.execute("SELECT COUNT(*) AS c FROM fraud_users WHERE is_blocked=0 AND (rejected_count>0 OR duplicate_receipts>0)").fetchone()["c"]
        revenue = conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM orders WHERE status='paid'").fetchone()["s"]
        active_subs = conn.execute("SELECT COUNT(*) AS c FROM subscriptions WHERE status='active'").fetchone()["c"]

    await message.answer(
        "📊 <b>Статистика клуба</b>\n\n"
        f"Пользователей в боте: <b>{users_count}</b>\n"
        f"Всего заявок: <b>{orders_count}</b>\n"
        f"Оплачено: <b>{paid_count}</b>\n"
        f"Ночной автодоступ ожидает проверки: <b>{night_auto_count}</b>\n"
        f"Антифрод блокировок: <b>{blocked_count}</b>\n"
        f"Подозрительных пользователей: <b>{suspicious_count}</b>\n"
        f"Активных подписок: <b>{active_subs}</b>\n"
        f"Выручка после подтверждения: <b>{revenue}₽</b>"
    )


# =========================
# ПРОВЕРКА ПОДПИСОК
# =========================

async def subscription_checker():
    """
    Проверяет подписки 1 раз в 12 часов.

    Если CHANNEL_ID не указан, бот будет только напоминать о продлении,
    но не сможет удалять пользователей из канала.

    Для удаления бот должен быть админом канала с правом банить пользователей.
    """
    while True:
        try:
            current_time = now_utc()

            with db() as conn:
                subs = conn.execute("""
                SELECT * FROM subscriptions
                WHERE status='active' AND expires_at IS NOT NULL
                """).fetchall()

            for sub in subs:
                user_id = int(sub["user_id"])
                expires_at = str_to_dt(sub["expires_at"])

                if not expires_at:
                    continue

                if sub["reminded_3_days"] == 0 and current_time < expires_at <= current_time + timedelta(days=3):
                    try:
                        await bot.send_message(
                            user_id,
                            "🕊 Твой доступ в закрытый клуб скоро закончится.\n\n"
                            "Чтобы остаться среди своих, продли подписку в меню бота 🤍",
                            reply_markup=tariffs_menu(),
                        )

                        with db() as conn:
                            conn.execute(
                                "UPDATE subscriptions SET reminded_3_days=1 WHERE user_id=?",
                                (user_id,),
                            )
                    except Exception as e:
                        logger.warning("Не удалось отправить напоминание %s: %s", user_id, e)

                if expires_at <= current_time:
                    if CHANNEL_ID is not None:
                        try:
                            await bot.ban_chat_member(CHANNEL_ID, user_id)
                            await bot.unban_chat_member(CHANNEL_ID, user_id, only_if_banned=True)
                        except Exception as e:
                            logger.warning("Не удалось удалить пользователя %s из канала: %s", user_id, e)

                    with db() as conn:
                        conn.execute(
                            "UPDATE subscriptions SET status='expired' WHERE user_id=?",
                            (user_id,),
                        )

                    try:
                        await bot.send_message(
                            user_id,
                            "Срок доступа в клуб закончился.\n\n"
                            "Ты можешь продлить подписку в меню бота 🤍",
                            reply_markup=tariffs_menu(),
                        )
                    except Exception:
                        pass

        except Exception as e:
            logger.exception("Ошибка в subscription_checker: %s", e)

        await asyncio.sleep(12 * 60 * 60)


# =========================
# HEALTH CHECK ДЛЯ RAILWAY
# =========================

async def health(request):
    return web.Response(text="OK")


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)

    runner = web.AppRunner(app)
    await runner.setup()

    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()

    logger.info("Health server started on port %s", PORT)


# =========================
# FALLBACK / ЗАПУСК
# =========================

@router.message()
async def fallback(message: Message):
    upsert_user(message)
    await message.answer(
        "Я помогу выбрать тариф и попасть в закрытый клуб 🕊",
        reply_markup=main_menu(),
    )


async def main():
    init_db()
    asyncio.create_task(start_health_server())
    asyncio.create_task(subscription_checker())
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
