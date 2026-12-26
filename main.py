import asyncio
import logging
import os
import random
import re
from datetime import datetime, timedelta, time as dt_time
from zoneinfo import ZoneInfo
from aiohttp import web
import asyncpg
from rapidfuzz import fuzz, process

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter, TelegramUnauthorizedError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove, LabeledPrice, PreCheckoutQuery
)
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

TOKEN = os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_BOT_TOKEN")
if not TOKEN:
    raise SystemExit("Не найден токен: задайте переменную окружения BOT_TOKEN")
DATABASE_URL = os.getenv("DATABASE_URL")
if not DATABASE_URL:
    raise SystemExit("Не найден DATABASE_URL. Включите PostgreSQL в настройках Airlok.")

ADMIN_IDS = {1170169366}
if os.getenv("ADMIN_IDS"):
    ADMIN_IDS.update(int(x.strip()) for x in os.getenv("ADMIN_IDS").split(",") if x.strip().isdigit())

TRACK = "Nürburgring"

# Платный доступ: сколько дней пробный период, цена в Telegram Stars и срок оплаты
TRIAL_DAYS = int(os.getenv("TRIAL_DAYS", "14"))
PRICE_STARS = int(os.getenv("PRICE_STARS", "10"))
PAID_DAYS = int(os.getenv("PAID_DAYS", "30"))

SEASON_CURRENT = "after_patch"
SEASON_LEGACY = "before_patch"
SEASON_LABELS = {
    SEASON_CURRENT: "Обновленная физика",
    SEASON_LEGACY: "До обновления",
}

DAILY_CHAT_ID = -1004321825624
DAILY_THREAD_ID = 2179
DAILY_TZ = ZoneInfo("Europe/Moscow")
DAILY_HOUR = 15
DAILY_MINUTE = 0
WEEKLY_WEEKDAY = 0
WEEKLY_HOUR = 13
WEEKLY_MINUTE = 0

MOTIVATION_LINES = [
    "Один чистый круг лучше десяти грязных.",
    "Зелёный ад не прощает ошибок — но награждает точных.",
    "Сегодняшний круг — завтрашний личный рекорд.",
    "Не забудь записать результат в бота ⏱",
    "Трасса ждёт. Пиши время в @Racer_cpm2_bot",
    "Каждый круг — шаг к вершине рейтинга.",
]

pool = None
storage = MemoryStorage()
dp = Dispatcher(storage=storage)

def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS

async def is_whitelisted(user_id: int) -> bool:
    if is_admin(user_id):
        return True
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT 1 FROM whitelist WHERE telegram_id = $1", user_id)
        return row is not None

async def whitelist_add(telegram_id: int, added_by: int) -> bool:
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO whitelist (telegram_id, added_by) VALUES ($1, $2) ON CONFLICT DO NOTHING",
            telegram_id, added_by,
        )
        return True

async def whitelist_remove(telegram_id: int) -> bool:
    if telegram_id in ADMIN_IDS:
        return False
    async with pool.acquire() as conn:
        res = await conn.execute("DELETE FROM whitelist WHERE telegram_id = $1", telegram_id)
        return res == "DELETE 1"

async def whitelist_list():
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT telegram_id, added_by, created_at FROM whitelist ORDER BY created_at"
        )

def get_main_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="➕ Добавить результат"), KeyboardButton(text="🏆 Топ")],
            [KeyboardButton(text="👤 Пилоты"), KeyboardButton(text="🏎 Машины")],
            [KeyboardButton(text="📋 Мои результаты"), KeyboardButton(text="📊 Статистика")],
            [KeyboardButton(text="🏁 Ивент"), KeyboardButton(text="❓ Помощь")],
        ],
        resize_keyboard=True,
        input_field_placeholder="Выбери действие или напиши команду",
    )

class AddResult(StatesGroup):
    choosing_car_source = State()
    waiting_for_car = State()
    waiting_for_time = State()
    waiting_for_proof = State()
    confirming_car = State()
    choosing_class = State()

class EditCar(StatesGroup):
    choosing_car = State()
    waiting_name = State()
    waiting_photo = State()
    waiting_power = State()
    waiting_torque = State()
    waiting_transmission = State()
    waiting_drivetrain = State()

def normalize_car_name(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold(), flags=re.UNICODE)

MIN_LAP_MS = 2 * 60 * 1000
MAX_LAP_MS = 30 * 60 * 1000

def parse_time(time_str: str):
    time_str = time_str.strip().replace(",", ".")
    match = re.match(r"^(?:(\d+):)?(\d{1,2})\.(\d{1,3})$", time_str)
    if not match:
        return None
    minutes = int(match.group(1) or 0)
    seconds = int(match.group(2))
    if seconds >= 60:
        return None
    ms_str = match.group(3).ljust(3, "0")[:3]
    total = minutes * 60000 + seconds * 1000 + int(ms_str)
    if total < MIN_LAP_MS or total > MAX_LAP_MS:
        return None
    return total

def format_time(ms: int) -> str:
    minutes, seconds, millis = ms // 60000, (ms % 60000) // 1000, ms % 1000
    return f"{minutes}:{seconds:02d}.{millis:03d}" if minutes > 0 else f"{seconds}.{millis:03d}"

def format_delta(ms_diff: int) -> str:
    sign = "+" if ms_diff > 0 else "−"
    return f"{sign}{format_time(abs(ms_diff))}"

PAGE_SIZE = 8

def page_slice(items, page: int):
    pages = max(1, (len(items) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    return items[page * PAGE_SIZE:(page + 1) * PAGE_SIZE], page, pages

def nav_row(prefix: str, page: int, pages: int):
    if pages <= 1:
        return []
    row = []
    if page > 0:
        row.append(InlineKeyboardButton(text="◀", callback_data=f"{prefix}:{page - 1}"))
    row.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data="noop"))
    if page < pages - 1:
        row.append(InlineKeyboardButton(text="▶", callback_data=f"{prefix}:{page + 1}"))
    return [row]

def header(icon: str, title: str, *parts) -> str:
    sub = " · ".join(str(p) for p in parts if p)
    return f"{icon} <b>{title}</b>\n" + (f"<i>{sub}</i>\n" if sub else "")

def parse_page(data: str) -> int:
    try:
        return int(data.split(":", 1)[1])
    except (IndexError, ValueError):
        return 0

CLASSES = ["A", "B", "C", "D", "S", "U", "F1"]
CLASS_ORDER = {c: i for i, c in enumerate(CLASSES)}

def class_tag(car_class) -> str:
    return f"[{car_class}]" if car_class else "[–]"

def class_title(car_class) -> str:
    if car_class == "all":
        return "Все классы вместе"
    if car_class == "none" or not car_class:
        return "Без класса"
    return f"Класс {car_class}"

def class_sort_key(car_class):
    return CLASS_ORDER.get(car_class, len(CLASSES))

def valid_class_arg(value) -> bool:
    return value in CLASSES or value in ("all", "none")

def class_sql(car_class, alias: str = "r") -> str:
    """Безопасный кусок SQL для фильтра по классу (значение берётся только из белого списка)."""
    if car_class is None or car_class == "all":
        return ""
    if car_class == "none":
        return f" AND {alias}.car_class IS NULL"
    if car_class in CLASSES:
        return f" AND {alias}.car_class = '{car_class}'"
    raise ValueError("bad class")

async def build_result_facts(time_ms: int, car_class=None) -> str:
    leader = await get_leader_time_ms(SEASON_CURRENT, car_class or "none")
    if leader is None:
        return ""
    who = f"класса {car_class}" if car_class else "бота"
    lines = ["\n📌 <b>Немного контекста</b>"]
    if time_ms <= leader:
        lines.append(f"🏆 Это лучшее время {who} прямо сейчас!")
    else:
        lines.append(f"📉 До лидера {who}: <b>{format_delta(time_ms - leader)}</b>")
    return "\n".join(lines)

async def init_db():
    global pool
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    async with pool.acquire() as conn:
        await conn.execute("""CREATE TABLE IF NOT EXISTS users (
            telegram_id BIGINT PRIMARY KEY, username TEXT, full_name TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW())""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS cars (
            id SERIAL PRIMARY KEY, name_original TEXT NOT NULL, name_normalized TEXT NOT NULL UNIQUE,
            photo_file_id TEXT, power_hp INTEGER, torque_nm INTEGER, transmission TEXT, drivetrain TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW())""")
        for col, typ in [("photo_file_id","TEXT"),("power_hp","INTEGER"),("torque_nm","INTEGER"),("transmission","TEXT"),("drivetrain","TEXT")]:
            await conn.execute(f"ALTER TABLE cars ADD COLUMN IF NOT EXISTS {col} {typ}")
        await conn.execute("""CREATE TABLE IF NOT EXISTS results (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users(telegram_id),
            car_id INTEGER NOT NULL REFERENCES cars(id),
            time_ms INTEGER NOT NULL,
            time_display TEXT NOT NULL,
            track TEXT NOT NULL,
            proof_file_id TEXT,
            proof_type TEXT,
            created_at TIMESTAMPTZ DEFAULT NOW(),
            updated_at TIMESTAMPTZ DEFAULT NOW())""")
        await conn.execute("ALTER TABLE results ADD COLUMN IF NOT EXISTS proof_file_id TEXT")
        await conn.execute("ALTER TABLE results ADD COLUMN IF NOT EXISTS proof_type TEXT")
        await conn.execute("ALTER TABLE results ADD COLUMN IF NOT EXISTS season TEXT")
        await conn.execute("UPDATE results SET season = $1 WHERE season IS NULL", SEASON_LEGACY)
        await conn.execute("ALTER TABLE results ADD COLUMN IF NOT EXISTS car_class TEXT")
        await conn.execute("UPDATE results SET proof_type = 'photo' WHERE proof_type = 'фото'")
        await conn.execute("UPDATE results SET proof_type = 'video' WHERE proof_type = 'видео'")
        await conn.execute("""CREATE TABLE IF NOT EXISTS whitelist (
            telegram_id BIGINT PRIMARY KEY,
            added_by BIGINT,
            created_at TIMESTAMPTZ DEFAULT NOW())""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS access (
            user_id BIGINT PRIMARY KEY,
            trial_until TIMESTAMPTZ NOT NULL,
            paid_until TIMESTAMPTZ)""")
        await conn.execute("""CREATE TABLE IF NOT EXISTS payments (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            stars INTEGER NOT NULL,
            days INTEGER NOT NULL,
            charge_id TEXT NOT NULL UNIQUE,
            refunded BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ DEFAULT NOW())""")
        for aid in ADMIN_IDS:
            await conn.execute(
                "INSERT INTO whitelist (telegram_id, added_by) VALUES ($1, $1) ON CONFLICT DO NOTHING",
                aid,
            )
    logger.info("PostgreSQL база инициализирована")

async def get_or_create_user(telegram_id, username, full_name):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO users (telegram_id, username, full_name) VALUES ($1,$2,$3) ON CONFLICT (telegram_id) DO NOTHING",
            telegram_id, username, full_name)

async def find_similar_cars(normalized, limit=5):
    async with pool.acquire() as conn:
        rows = await conn.fetch("SELECT id, name_original, name_normalized FROM cars")
    if not rows:
        return []
    choices = {r["name_normalized"]: r for r in rows}
    results = process.extract(normalized, choices.keys(), scorer=fuzz.ratio, limit=limit, score_cutoff=70)
    return [(choices[name], score) for name, score, _ in results]

async def get_or_create_car(name_original):
    normalized = normalize_car_name(name_original)
    if not normalized:
        raise ValueError("empty normalized car name")
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT id, name_original FROM cars WHERE name_normalized = $1", normalized)
        if row:
            return row["id"], row["name_original"], False
        row = await conn.fetchrow(
            "INSERT INTO cars (name_original, name_normalized) VALUES ($1,$2) RETURNING id, name_original",
            name_original.strip(), normalized)
        return row["id"], row["name_original"], True


async def get_user_best_ms(user_id, season=None, car_class=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT MIN(time_ms) as best FROM results WHERE user_id=$1 AND track=$2 AND season=$3 "
            "AND car_class IS NOT DISTINCT FROM $4",
            user_id, TRACK, season, car_class)
        return row["best"] if row else None

async def get_car_best(car_id, season=None, car_class=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT r.time_ms, r.time_display, u.username, u.full_name, u.telegram_id "
            "FROM results r JOIN users u ON u.telegram_id=r.user_id "
            "WHERE r.car_id=$1 AND r.track=$2 AND r.season=$3 AND r.car_class IS NOT DISTINCT FROM $4 "
            "ORDER BY r.time_ms ASC LIMIT 1",
            car_id, TRACK, season, car_class)

async def get_weekly_pilot_bests(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT DISTINCT ON (r.user_id, r.car_class) r.user_id, r.car_class, r.time_ms, r.time_display, "
            "c.name_original as car, u.username, u.full_name FROM results r "
            "JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id "
            "WHERE r.track=$1 AND r.season=$2 AND r.created_at >= NOW() - INTERVAL '7 days' "
            "ORDER BY r.user_id, r.car_class, r.time_ms ASC", TRACK, season)

async def get_weekly_biggest_progress(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT u.telegram_id, u.username, u.full_name, r.car_class, "
            "MIN(r.time_ms) FILTER (WHERE r.created_at >= NOW() - INTERVAL '7 days') as week_best, "
            "MIN(r.time_ms) FILTER (WHERE r.created_at < NOW() - INTERVAL '7 days') as prev_best "
            "FROM results r JOIN users u ON u.telegram_id=r.user_id WHERE r.track=$1 AND r.season=$2 "
            "GROUP BY u.telegram_id, u.username, u.full_name, r.car_class "
            "HAVING MIN(r.time_ms) FILTER (WHERE r.created_at >= NOW() - INTERVAL '7 days') IS NOT NULL "
            "AND MIN(r.time_ms) FILTER (WHERE r.created_at < NOW() - INTERVAL '7 days') IS NOT NULL",
            TRACK, season)
    best, best_delta = None, 0
    for r in rows:
        d = r["prev_best"] - r["week_best"]
        if d > best_delta:
            best_delta, best = d, r
    return best, best_delta

async def build_weekly_message() -> str:
    all_rows = await get_weekly_pilot_bests(SEASON_CURRENT)
    progress, delta = await get_weekly_biggest_progress(SEASON_CURRENT)
    lines = ["📅 <b>Итоги недели — " + TRACK + "</b>", "<i>" + SEASON_LABELS[SEASON_CURRENT] + "</i>\n"]
    if not all_rows:
        lines.append("За неделю результатов пока нет.")
    else:
        by_class = {}
        for r in all_rows:
            by_class.setdefault(r["car_class"], []).append(r)
        for c in sorted(by_class, key=class_sort_key):
            top = sorted(by_class[c], key=lambda r: r["time_ms"])[:3]
            lines.append("<b>%s — топ-3</b>:" % ("Класс " + c if c else "Без класса"))
            for i, r in enumerate(top, 1):
                name = ("@" + r["username"]) if r["username"] else r["full_name"]
                lines.append("%s. <b>%s</b> — %s\n%s" % (i, r["time_display"], r["car"], name))
            lines.append("")
    if progress and delta > 0:
        name = ("@" + progress["username"]) if progress["username"] else progress["full_name"]
        lines.append("<b>Прогресс %s:</b> %s\n%s → %s (<b>%s</b>)" % (
            class_tag(progress["car_class"]), name, format_time(progress["prev_best"]),
            format_time(progress["week_best"]), format_delta(-delta)))
    lines.append("\n@Racer_cpm2_bot")
    return "\n".join(lines)

async def send_weekly_digest(bot: Bot):
    try:
        await bot.send_message(DAILY_CHAT_ID, await build_weekly_message(), parse_mode="HTML", message_thread_id=DAILY_THREAD_ID)
    except Exception as e:
        logger.error("weekly: %s", e)

async def weekly_broadcast_loop(bot: Bot):
    while True:
        now = datetime.now(DAILY_TZ)
        days_ahead = (WEEKLY_WEEKDAY - now.weekday()) % 7
        target = now.replace(hour=WEEKLY_HOUR, minute=WEEKLY_MINUTE, second=0, microsecond=0) + timedelta(days=days_ahead)
        if target <= now:
            target += timedelta(days=7)
        await asyncio.sleep((target - now).total_seconds())
        await send_weekly_digest(bot)
        await asyncio.sleep(60)

async def finalize_result(message: Message, state: FSMContext, proof_file_id: str, proof_type: str, bot: Bot):
    data = await state.get_data()
    user_id = message.from_user.id
    await get_or_create_user(user_id, message.from_user.username, message.from_user.full_name or "")
    car_class = data.get("car_class")
    prev_pb = await get_user_best_ms(user_id, SEASON_CURRENT, car_class)
    prev_car = await get_car_best(data["car_id"], SEASON_CURRENT, car_class)
    await add_result(user_id, data["car_id"], data["time_ms"], data["time_display"], proof_file_id, proof_type, car_class=car_class)
    await state.clear()
    facts = await build_result_facts(data["time_ms"], car_class)
    cls_label = (" класса %s" % car_class) if car_class else ""
    extra = []
    if prev_pb is None:
        extra.append("🌱 Первый результат в сезоне%s!" % cls_label)
    elif data["time_ms"] < prev_pb:
        extra.append("🎯 <b>Личный рекорд!</b> %s" % format_delta(data["time_ms"] - prev_pb))
    is_car = prev_car is None or data["time_ms"] < prev_car["time_ms"]
    if is_car:
        extra.append("🏆 <b>Рекорд машины</b> %s%s" % (data["car_name"], cls_label))
    extra_txt = ("\n" + "\n".join(extra)) if extra else ""
    await message.answer(
        "✅ <b>Сохранено</b>\n🏎 <b>%s</b> %s\n⏱ <code>%s</code> · %s\n📎 %s%s%s" % (
            data["car_name"], class_tag(car_class), data["time_display"], SEASON_LABELS[SEASON_CURRENT], {"photo": "фото", "video": "видео"}.get(proof_type, proof_type), extra_txt, facts),
        parse_mode="HTML", reply_markup=get_main_keyboard())
    if is_car:
        name = ("@" + message.from_user.username) if message.from_user.username else message.from_user.full_name
        prev_txt = (" (было %s, %s)" % (prev_car["time_display"], format_delta(data["time_ms"] - prev_car["time_ms"]))) if prev_car else ""
        try:
            await bot.send_message(DAILY_CHAT_ID,
                "🏆 <b>Новый рекорд машины!</b>\n🏎 %s %s\n⏱ <b>%s</b>%s\n👤 %s" % (
                    data["car_name"], class_tag(car_class), data["time_display"], prev_txt, name),
                parse_mode="HTML", message_thread_id=DAILY_THREAD_ID)
        except Exception as e:
            logger.error("grp: %s", e)
        if prev_car and prev_car["telegram_id"] != user_id:
            try:
                await bot.send_message(prev_car["telegram_id"],
                    "⚡ Твой рекорд на <b>%s</b> %s побит!\nБыло: <b>%s</b>\nСтало: <b>%s</b> (%s)\nПилот: %s" % (
                        data["car_name"], class_tag(car_class), prev_car["time_display"], data["time_display"],
                        format_delta(data["time_ms"] - prev_car["time_ms"]), name),
                    parse_mode="HTML")
            except Exception as e:
                logger.error("holder: %s", e)

@dp.message(AddResult.waiting_for_proof, F.photo)
async def process_proof_photo_v2(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.photo[-1].file_id, "photo", bot)

@dp.message(AddResult.waiting_for_proof, F.video)
async def process_proof_video_v2(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.video.file_id, "video", bot)

@dp.callback_query(F.data == "apply_whitelist")
async def apply_whitelist(callback: CallbackQuery, bot: Bot):
    uid = callback.from_user.id
    if await is_whitelisted(uid):
        await callback.answer("Уже в списке", show_alert=True)
        return
    name = ("@" + callback.from_user.username) if callback.from_user.username else callback.from_user.full_name
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Принять", callback_data="wl_yes:%s" % uid),
        InlineKeyboardButton(text="Отклонить", callback_data="wl_no:%s" % uid),
    ]])
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, "Заявка\n%s\n<code>%s</code>" % (name, uid), parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logger.error("%s", e)
    await callback.answer("Отправлено", show_alert=True)

@dp.callback_query(F.data.startswith("wl_yes:"))
async def wl_yes(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split(":")[1])
    await whitelist_add(uid, callback.from_user.id)
    await callback.message.edit_text("OK %s" % uid)
    await callback.answer()
    try:
        await callback.bot.send_message(uid, "Доступ открыт")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("wl_no:"))
async def wl_no(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split(":")[1])
    await callback.message.edit_text("NO %s" % uid)
    await callback.answer()
    try:
        await callback.bot.send_message(uid, "Отклонено")
    except Exception:
        pass

# ===== EVENT / COMPETITION =====
EVENT_TZ = ZoneInfo("Europe/Moscow")

async def ensure_event_tables():
    async with pool.acquire() as conn:
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id SERIAL PRIMARY KEY,
                title TEXT NOT NULL,
                car_name TEXT NOT NULL,
                car_name_stock TEXT NOT NULL,
                prize TEXT,
                starts_at TIMESTAMPTZ NOT NULL,
                ends_at TIMESTAMPTZ NOT NULL,
                active BOOLEAN DEFAULT TRUE,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS event_regs (
                event_id INTEGER REFERENCES events(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                PRIMARY KEY (event_id, user_id)
            )""")
        await conn.execute("""
            CREATE TABLE IF NOT EXISTS event_results (
                id SERIAL PRIMARY KEY,
                event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
                user_id BIGINT NOT NULL,
                time_ms INTEGER NOT NULL,
                time_display TEXT NOT NULL,
                proof_file_id TEXT,
                proof_type TEXT,
                result_id INTEGER,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )""")
        row = await conn.fetchrow("SELECT id FROM events ORDER BY id DESC LIMIT 1")
        if not row:
            starts = datetime(2026, 12, 9, 10, 0, tzinfo=EVENT_TZ)
            ends = starts + timedelta(days=5)
            await conn.execute(
                """INSERT INTO events (title, car_name, car_name_stock, prize, starts_at, ends_at, active)
                   VALUES ($1,$2,$3,$4,$5,$6,TRUE)""",
                "Civic EK9 Stock Challenge",
                "Honda Civic EK9",
                "Honda Civic EK9 stock",
                "Porsche GT3 RS",
                starts, ends,
            )
            logger.info("Seeded Civic EK9 event %s → %s", starts, ends)

async def get_active_event():
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT * FROM events WHERE active = TRUE ORDER BY id DESC LIMIT 1"
        )

async def event_status(ev) -> str:
    now = datetime.now(EVENT_TZ)
    if now < ev["starts_at"]:
        return "upcoming"
    if now > ev["ends_at"]:
        return "finished"
    return "live"

async def is_event_registered(event_id, user_id) -> bool:
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM event_regs WHERE event_id=$1 AND user_id=$2",
            event_id, user_id,
        )
        return row is not None

async def event_register(event_id, user_id):
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO event_regs (event_id, user_id) VALUES ($1,$2) ON CONFLICT DO NOTHING",
            event_id, user_id,
        )

async def get_event_leaderboard(event_id, limit=20):
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT DISTINCT ON (er.user_id) er.user_id, er.time_ms, er.time_display,
                      u.username, u.full_name, er.created_at
               FROM event_results er
               JOIN users u ON u.telegram_id = er.user_id
               WHERE er.event_id = $1
               ORDER BY er.user_id, er.time_ms ASC""",
            event_id,
        )

async def get_event_leader_time(event_id):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT MIN(time_ms) as best FROM event_results WHERE event_id=$1",
            event_id,
        )
        return row["best"] if row else None

async def add_event_result(event_id, user_id, time_ms, time_display, proof_file_id, proof_type, result_id=None):
    async with pool.acquire() as conn:
        await conn.execute(
            """INSERT INTO event_results
               (event_id, user_id, time_ms, time_display, proof_file_id, proof_type, result_id)
               VALUES ($1,$2,$3,$4,$5,$6,$7)""",
            event_id, user_id, time_ms, time_display, proof_file_id, proof_type, result_id,
        )

def format_event_remaining(ev) -> str:
    now = datetime.now(EVENT_TZ)
    if now < ev["starts_at"]:
        d = ev["starts_at"] - now
    elif now < ev["ends_at"]:
        d = ev["ends_at"] - now
    else:
        return "завершён"
    hours, rem = divmod(int(d.total_seconds()), 3600)
    days, hours = divmod(hours, 24)
    mins = rem // 60
    if days:
        return f"{days}д {hours}ч"
    return f"{hours}ч {mins}м"

async def build_event_board_text(ev, limit=50) -> str:
    status = await event_status(ev)
    rows = await get_event_leaderboard(ev["id"], limit=limit)
    rows = sorted(rows, key=lambda r: r["time_ms"])[:limit]
    starts = ev["starts_at"]
    if starts.tzinfo is None:
        starts = starts.replace(tzinfo=EVENT_TZ)
    ends = ev["ends_at"]
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=EVENT_TZ)
    now = datetime.now(EVENT_TZ)
    total_days = max(1, (ends.astimezone(EVENT_TZ).date() - starts.astimezone(EVENT_TZ).date()).days)
    if now.date() < starts.astimezone(EVENT_TZ).date():
        day_n = 0
    else:
        day_n = min(total_days, (now.date() - starts.astimezone(EVENT_TZ).date()).days + 1)
    lines = [
        f"🏁 <b>{ev['title']}</b>",
    ]
    if status == "upcoming":
        lines.append(f"⏱ Старт: {starts.astimezone(EVENT_TZ).strftime('%d.%m %H:%M МСК')}")
        lines.append(f"До старта: <b>{format_event_remaining(ev)}</b>")
    elif status == "live":
        lines.append(f"День <b>{day_n}</b> из {total_days} · осталось <b>{format_event_remaining(ev)}</b>")
    else:
        lines.append("⏹ <b>Завершён</b>")
    lines.append("")
    if not rows:
        lines.append("Пока нет результатов.")
    else:
        lines.append("<b>Рейтинг</b>")
        for idx, r in enumerate(rows, 1):
            name = f"@{r['username']}" if r["username"] else (r["full_name"] or "пилот")
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(idx, f"{idx}.")
            lines.append(f"{medal} {name} — <b>{r['time_display']}</b>")
    lines.append("")
    lines.append(f"<i>Обновлено {now.strftime('%H:%M')} МСК · нажми 🔄 чтобы обновить</i>")
    return "\n".join(lines)


async def build_event_inline_keyboard(ev, uid: int) -> InlineKeyboardMarkup:
    row = [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"event_board:{ev['id']}")]
    status = await event_status(ev)
    if status != "finished" and uid and await is_whitelisted(uid):
        reg = await is_event_registered(ev["id"], uid)
        if reg:
            row.append(InlineKeyboardButton(text="📋 Мой лучший", callback_data=f"event_my:{ev['id']}"))
            if status == "live":
                row.append(InlineKeyboardButton(text="➕ Сдать", callback_data=f"event_add:{ev['id']}"))
        else:
            row.append(InlineKeyboardButton(text="✅ Регистрация", callback_data=f"event_reg:{ev['id']}"))
    return InlineKeyboardMarkup(inline_keyboard=[row])


class EventAdd(StatesGroup):
    waiting_time = State()
    waiting_proof = State()


@dp.message(Command("event"))
@dp.message(F.text == "🏁 Ивент")
async def cmd_event(message: Message, state: FSMContext):
    await state.clear()
    try:
        await ensure_event_tables()
    except Exception as e:
        logger.error("event tables: %s", e)
    ev = await get_active_event()
    if not ev:
        await message.answer("Сейчас нет активного ивента.")
        return
    if not await is_whitelisted(message.from_user.id):
        await message.answer("Ивент только для whitelist. Нажми «Заявка на допуск» в /start.")
        return
    if await event_status(ev) == "finished":
        await message.answer(build_event_winners_text(ev, await _event_board_rows(ev["id"])), parse_mode="HTML")
        return
    text = await build_event_board_text(ev)
    kb = await build_event_inline_keyboard(ev, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@dp.callback_query(F.data.startswith("event_board:"))
async def event_board_cb(callback: CallbackQuery):
    eid = int(callback.data.split(":")[1])
    ev = await get_active_event()
    if not ev or ev["id"] != eid:
        await callback.answer("Ивент недоступен", show_alert=True)
        return
    if await event_status(ev) == "finished":
        try:
            await callback.message.edit_text(build_event_winners_text(ev, await _event_board_rows(ev["id"])), parse_mode="HTML")
        except Exception:
            pass
        await callback.answer()
        return
    text = await build_event_board_text(ev)
    kb = await build_event_inline_keyboard(ev, callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Обновлено")
    except Exception:
        await callback.answer()


@dp.callback_query(F.data.startswith("event_reg:"))
async def event_reg_cb(callback: CallbackQuery):
    eid = int(callback.data.split(":")[1])
    if not await is_whitelisted(callback.from_user.id):
        await callback.answer("Нужен whitelist", show_alert=True)
        return
    ev = await get_active_event()
    if not ev or ev["id"] != eid:
        await callback.answer("Ивент недоступен", show_alert=True)
        return
    if await event_status(ev) == "finished":
        await callback.answer("Ивент уже завершён", show_alert=True)
        return
    await event_register(eid, callback.from_user.id)
    await callback.answer("Ты в ивенте! ✅")
    await callback.message.answer(
        f"✅ Регистрация на <b>{ev['title']}</b> принята.\n"
        f"Машина: <b>{ev['car_name']}</b> (сток).\n"
        f"Когда ивент идёт — жми «🏁 Ивент» → «Сдать круг».",
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("event_add:"))
async def event_add_cb(callback: CallbackQuery, state: FSMContext):
    eid = int(callback.data.split(":")[1])
    ev = await get_active_event()
    if not ev or ev["id"] != eid:
        await callback.answer("Ивент недоступен", show_alert=True)
        return
    if await event_status(ev) != "live":
        await callback.answer("Сейчас нельзя сдавать (не идёт ивент)", show_alert=True)
        return
    if not await is_whitelisted(callback.from_user.id):
        await callback.answer("Нужен допуск", show_alert=True)
        return
    if not await is_event_registered(eid, callback.from_user.id):
        await callback.answer("Сначала зарегистрируйся", show_alert=True)
        return
    await state.set_state(EventAdd.waiting_time)
    await state.update_data(event_id=eid)
    await callback.message.answer(
        f"🏁 Ивент: <b>{ev['title']}</b>\n"
        f"Машина: <b>{ev['car_name']}</b> (подставится сама)\n\n"
        f"Введи время круга:\n<code>7:12.345</code>\n\n/cancel — отмена",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(EventAdd.waiting_time)
async def event_time(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Нужен текст со временем.")
        return
    if message.text.strip().startswith("/"):
        await state.clear()
        await message.answer("Отменено.", reply_markup=get_main_keyboard())
        return
    ms = parse_time(message.text)
    if ms is None:
        await message.answer("Не понял время. Пример: <code>7:12.345</code>", parse_mode="HTML")
        return
    await state.update_data(time_ms=ms, time_display=format_time(ms))
    await state.set_state(EventAdd.waiting_proof)
    await message.answer("Пришли скриншот круга (фото).")


@dp.message(EventAdd.waiting_proof, F.photo)
async def event_proof_photo(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    ev = await get_active_event()
    if not ev or ev["id"] != data.get("event_id"):
        await state.clear()
        await message.answer("Ивент недоступен.")
        return
    if await event_status(ev) != "live":
        await state.clear()
        await message.answer("Ивент уже не идёт.")
        return
    uid = message.from_user.id
    if not await is_whitelisted(uid):
        await state.clear()
        await message.answer("Нужен допуск.")
        return
    await get_or_create_user(uid, message.from_user.username, message.from_user.full_name or "")
    prev_leader = await get_event_leader_time(ev["id"])
    prev_user_best = None
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT MIN(time_ms) as best FROM event_results WHERE event_id=$1 AND user_id=$2",
            ev["id"], uid,
        )
        if r and r["best"] is not None:
            prev_user_best = r["best"]
    car_id, car_name, _ = await get_or_create_car(ev["car_name_stock"])
    await add_result(uid, car_id, data["time_ms"], data["time_display"], message.photo[-1].file_id, "photo")
    result_id = None
    async with pool.acquire() as conn:
        r = await conn.fetchrow(
            "SELECT id FROM results WHERE user_id=$1 AND car_id=$2 AND time_ms=$3 ORDER BY id DESC LIMIT 1",
            uid, car_id, data["time_ms"],
        )
        if r:
            result_id = r["id"]
    await add_event_result(ev["id"], uid, data["time_ms"], data["time_display"], message.photo[-1].file_id, "photo", result_id)
    await state.clear()
    extra = []
    if prev_user_best is None or data["time_ms"] < prev_user_best:
        if prev_user_best is not None:
            extra.append(f"🔥 Личный рекорд ивента! {format_delta(data['time_ms'] - prev_user_best)}")
        else:
            extra.append("🆕 Первый круг в ивенте!")
    is_lead = prev_leader is None or data["time_ms"] < prev_leader
    if is_lead:
        extra.append("🥇 Ты лидер ивента!")
    extra_txt = ("\n" + "\n".join(extra)) if extra else ""
    await message.answer(
        f"✅ Круг принят в ивент и в общий рейтинг.\n"
        f"🏎 <b>{ev['car_name_stock']}</b>\n"
        f"⏱ {data['time_display']}{extra_txt}",
        parse_mode="HTML",
        reply_markup=get_main_keyboard(),
    )
    if is_lead:
        name = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
        try:
            await bot.send_message(
                DAILY_CHAT_ID,
                f"🏁 <b>Новый лидер ивента!</b>\n"
                f"{ev['title']}\n"
                f"👤 {name}\n"
                f"⏱ <b>{data['time_display']}</b>\n"
                f"🏎 {ev['car_name']}",
                parse_mode="HTML",
                message_thread_id=DAILY_THREAD_ID,
            )
        except Exception as e:
            logger.error("event lead notify: %s", e)


@dp.message(EventAdd.waiting_proof)
async def event_proof_need_photo(message: Message, state: FSMContext):
    if message.text and message.text.strip().startswith("/"):
        await state.clear()
        await message.answer("Отменено.", reply_markup=get_main_keyboard())
        return
    await message.answer("Нужен именно скриншот (фото).")


@dp.callback_query(F.data.startswith("event_my:"))
async def event_my_cb(callback: CallbackQuery):
    eid = int(callback.data.split(":")[1])
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT time_display, time_ms, created_at FROM event_results "
            "WHERE event_id=$1 AND user_id=$2 ORDER BY time_ms ASC LIMIT 1",
            eid, callback.from_user.id,
        )
    if not row:
        await callback.answer("Пока нет кругов", show_alert=True)
        return
    await callback.message.answer(
        f"📋 Твой лучший в ивенте: <b>{row['time_display']}</b>",
        parse_mode="HTML",
    )
    await callback.answer()

# ===== EVENT ANNOUNCE PATCH (start / daily 10:00 / finish) =====

async def _event_ensure_announce_cols():
    async with pool.acquire() as conn:
        await conn.execute(
            "ALTER TABLE events ADD COLUMN IF NOT EXISTS start_announced BOOLEAN DEFAULT FALSE"
        )
        await conn.execute(
            "ALTER TABLE events ADD COLUMN IF NOT EXISTS finish_announced BOOLEAN DEFAULT FALSE"
        )
        await conn.execute(
            "ALTER TABLE events ADD COLUMN IF NOT EXISTS last_daily_on DATE"
        )


def _pilot_name(row) -> str:
    if row.get("username"):
        return f"@{row['username']}"
    return row.get("full_name") or "пилот"


def _medal(i: int) -> str:
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")


async def _event_board_rows(event_id):
    rows = await get_event_leaderboard(event_id, limit=200)
    return sorted(rows, key=lambda r: r["time_ms"])


def build_event_start_text(ev) -> str:
    starts = ev["starts_at"].astimezone(EVENT_TZ).strftime("%d.%m %H:%M")
    ends = ev["ends_at"].astimezone(EVENT_TZ).strftime("%d.%m %H:%M")
    return (
        f"🏁 <b>ОФИЦИАЛЬНЫЙ СТАРТ</b>\n"
        f"@всех · <b>{ev['title']}</b>\n\n"
        f"Объявляю старт ивента на <b>самый быстрый круг Нюрбургринга</b>.\n\n"
        f"🏎 <b>Автомобиль:</b> Honda Civic EK9 — только сток\n"
        f"⏱ <b>Длительность:</b> {starts} → {ends} МСК (5 дней)\n\n"
        f"<b>Правила</b>\n"
        f"Каждый зарегистрированный пилот едет на <b>полностью стоковой</b> Honda Civic EK9.\n"
        f"У каждого гонщика есть <b>5 дней</b>, чтобы отточить навык и показать лучший чистый круг!\n\n"
        f"Покажите силу воли, настойчивость и мастерство — чтобы выдать лучшее время "
        f"и побороться за достойную награду! 🏆\n\n"
        f"🥇 1 место — <b>Porsche 911 GT3 RS</b> в особой ливрее победителя\n"
        f"🥈 2 место — автомобиль на выбор за <b>2500 golds</b>\n"
        f"🥉 3 место — <b>$10 000 000</b>\n\n"
        f"<b>Как сдать круг</b>\n"
        f"«🏁 Ивент» → «➕ Сдать круг (EK9)» → время → скриншот\n\n"
        f"Регистрация открыта. <b>Ивент стартовал!</b>\n"
        f"Удачи на Зелёном аду 🔥"
    )


def build_event_daily_text(ev, rows, day_n: int, remaining: str) -> str:
    lines = [
        f"🏁 <b>Ивент · день {day_n} из 5</b>",
        f"{ev['title']}",
        "",
        f"⏱ До финиша: <b>{remaining}</b>",
        "",
    ]
    if not rows:
        lines += [
            "Пока нет зачётных кругов.",
            "Успей зарегистрироваться и открыть счёт.",
            "«🏁 Ивент» → «Зарегистрироваться»",
        ]
    else:
        lines.append("<b>Рейтинг</b>")
        for i, r in enumerate(rows, 1):
            lines.append(f"{_medal(i)} {_pilot_name(r)} — <b>{r['time_display']}</b>")
        lines += [
            "",
            "Ещё не в таблице?",
            "«🏁 Ивент» → регистрация → «➕ Сдать круг»",
            "",
            "Борьба продолжается. Зелёный ад ждёт 🔥",
        ]
    return "\n".join(lines)


def build_event_winners_text(ev, rows) -> str:
    lines = [f"🏁 <b>{ev['title']}</b>", "⏹ <b>Ивент завершён</b>", ""]
    if not rows:
        lines.append("Зачётных кругов не было. Победителя нет.")
        return "\n".join(lines)
    prizes = {
        1: "Porsche 911 GT3 RS в ливрее победителя",
        2: "автомобиль на выбор за <b>2500 golds</b>",
        3: "<b>$10 000 000</b>",
    }
    lines.append("<b>Победители</b>")
    for i, r in enumerate(rows[:3], 1):
        lines.append(f"{_medal(i)} {_pilot_name(r)} — <b>{r['time_display']}</b>")
        lines.append(f"      🎁 {prizes[i]}")
    return "\n".join(lines)


def build_event_finish_text(ev, rows) -> str:
    lines = [
        f"⏹ <b>ИВЕНТ ЗАВЕРШЁН</b>",
        f"@всех · <b>{ev['title']}</b>",
        "",
        "Пять дней позади. Зелёный ад сказал своё слово.",
        "",
    ]
    if not rows:
        lines += [
            "Зачётных кругов не было.",
            "Ивент закрыт без победителя.",
            "До следующих стартов 🏎",
        ]
        return "\n".join(lines)

    winner = rows[0]
    lines += [
        f"🏆 <b>Победитель:</b> {_pilot_name(winner)} — <b>{winner['time_display']}</b>",
        f"Приз: <b>Porsche 911 GT3 RS</b> в ливрее победителя",
        "",
        "<b>Подиум</b>",
    ]
    prizes = {
        1: "",
        2: " — автомобиль на выбор за <b>2500 golds</b>",
        3: " — <b>$10 000 000</b>",
    }
    for i, r in enumerate(rows[:3], 1):
        extra = prizes.get(i, "")
        lines.append(f"{_medal(i)} {_pilot_name(r)} — <b>{r['time_display']}</b>{extra}")
    lines += [
        "",
        "Спасибо всем, кто регистрировался, крутил круги и боролся за каждую десятую.",
        "Вы показали характер.",
        "",
        "До встречи на следующих ивентах. Удачи на трассе 🏎",
    ]
    return "\n".join(lines)


async def _send_event_chat(bot: Bot, text: str):
    await bot.send_message(
        DAILY_CHAT_ID,
        text,
        parse_mode="HTML",
        message_thread_id=DAILY_THREAD_ID,
    )


async def event_start_announce_loop(bot: Bot):
    """Start once, daily at 10:00 MSK (mid days), finish once.
    Flags are updated ONLY after successful Telegram send.
    """
    while True:
        try:
            await ensure_event_tables()
            await _event_ensure_announce_cols()
            ev = await get_active_event()
            if not ev:
                await asyncio.sleep(60)
                continue
            if ev.get("finish_announced"):
                logger.info("Event %s finished and announced: event announcements stopped", ev["id"])
                return

            now = datetime.now(EVENT_TZ)
            starts = ev["starts_at"]
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=EVENT_TZ)
            ends = ev["ends_at"]
            if ends.tzinfo is None:
                ends = ends.replace(tzinfo=EVENT_TZ)

            # --- START ---
            if not ev.get("start_announced") and starts <= now < ends:
                try:
                    await _send_event_chat(bot, build_event_start_text(ev))
                    async with pool.acquire() as conn:
                        await conn.execute(
                            "UPDATE events SET start_announced = TRUE WHERE id = $1",
                            ev["id"],
                        )
                    logger.info("Event START announce sent id=%s", ev["id"])
                    ev = await get_active_event() or ev
                except Exception as e:
                    logger.error("event start announce (will retry): %s", e)

            # --- FINISH ---
            if not ev.get("finish_announced") and now >= ends:
                rows = await _event_board_rows(ev["id"])
                try:
                    await _send_event_chat(bot, build_event_finish_text(ev, rows))
                    async with pool.acquire() as conn:
                        await conn.execute(
                            "UPDATE events SET finish_announced = TRUE WHERE id = $1",
                            ev["id"],
                        )
                    logger.info("Event FINISH announce sent id=%s; event announcements stopped", ev["id"])
                    return
                except Exception as e:
                    logger.error("event finish announce (will retry): %s", e)
                await asyncio.sleep(60)
                continue

            # --- DAILY 10:00 (not start day, not end day) ---
            if starts <= now < ends:
                today = now.date()
                start_day = starts.astimezone(EVENT_TZ).date()
                end_day = ends.astimezone(EVENT_TZ).date()
                last = ev.get("last_daily_on")
                if hasattr(last, "isoformat"):
                    last_s = last.isoformat()
                else:
                    last_s = str(last) if last else ""
                at_ten = now.hour == 10 and now.minute < 2
                mid_day = start_day < today < end_day
                if at_ten and mid_day and last_s != today.isoformat():
                    rows = await _event_board_rows(ev["id"])
                    day_n = (today - start_day).days + 1
                    remaining = format_event_remaining(ev)
                    text = build_event_daily_text(ev, rows, day_n, remaining)
                    try:
                        await _send_event_chat(bot, text)
                        async with pool.acquire() as conn:
                            await conn.execute(
                                "UPDATE events SET last_daily_on = $2 WHERE id = $1",
                                ev["id"],
                                today,
                            )
                        logger.info("Event DAILY announce sent id=%s day=%s", ev["id"], today)
                    except Exception as e:
                        logger.error("event daily announce (will retry): %s", e)
        except Exception as e:
            logger.error("event_start_announce_loop: %s", e)
        await asyncio.sleep(30)


@dp.message(Command("event_announce"))
async def cmd_event_announce(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    ev = await get_active_event()
    if not ev:
        await message.answer("Нет активного ивента.")
        return
    status = await event_status(ev)
    if status == "finished":
        rows = await _event_board_rows(ev["id"])
        text = build_event_finish_text(ev, rows)
    elif status == "live":
        text = build_event_start_text(ev)
    else:
        text = build_event_start_text(ev).replace(
            "ОФИЦИАЛЬНЫЙ СТАРТ", "АНОНС ИВЕНТА"
        ).replace(
            "Ивент стартовал!", "Ивент скоро стартует!"
        )
    try:
        await _send_event_chat(bot, text)
        await message.answer("Анонс отправлен.")
    except Exception as e:
        await message.answer(f"Ошибка: {e}")

async def add_result(user_id, car_id, time_ms, time_display, proof_file_id=None, proof_type=None, season=None, car_class=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO results (user_id, car_id, time_ms, time_display, track, proof_file_id, proof_type, season, car_class) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            user_id, car_id, time_ms, time_display, TRACK, proof_file_id, proof_type, season, car_class)

async def get_top(limit=15, season=None, car_class="all"):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT r.user_id, r.time_ms, r.time_display, r.car_class, c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2""" + class_sql(car_class) + """
               ORDER BY r.time_ms ASC LIMIT $3""", TRACK, season, limit)

async def get_user_results(user_id):
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT r.id, r.time_display, r.time_ms, c.name_original as car, r.created_at, r.proof_file_id,
                      r.proof_type, r.season, r.car_class
               FROM results r JOIN cars c ON c.id=r.car_id
               WHERE r.user_id=$1 AND r.track=$2 ORDER BY r.time_ms ASC""", user_id, TRACK)
    return sorted(rows, key=lambda r: (class_sort_key(r["car_class"]), r["time_ms"]))

async def get_result_by_id(result_id: int):
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """SELECT r.id, r.time_display, r.time_ms, r.proof_file_id, r.proof_type, r.car_class,
                      c.name_original as car, u.username, u.full_name, r.user_id
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.id=$1""", result_id)

async def get_pilots_ranking_sorted(limit=15, season=None, car_class="all"):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT DISTINCT ON (r.user_id) r.user_id, r.time_ms, r.time_display, r.car_class,
                      c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2""" + class_sql(car_class) + """
               ORDER BY r.user_id, r.time_ms ASC""", TRACK, season)
    return sorted(rows, key=lambda r: r["time_ms"])[:limit]

async def get_leader_time_ms(season=None, car_class="all"):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT MIN(r.time_ms) as best FROM results r WHERE r.track=$1 AND r.season=$2" + class_sql(car_class),
            TRACK, season)
        return row["best"] if row else None

async def get_class_counts(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT car_class, COUNT(*) as cnt FROM results WHERE track=$1 AND season=$2 GROUP BY car_class",
            TRACK, season)
    return {r["car_class"]: int(r["cnt"]) for r in rows}

async def get_class_summary(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT car_class, COUNT(*) as cnt, COUNT(DISTINCT user_id) as pilots, MIN(time_ms) as best_ms
               FROM results WHERE track=$1 AND season=$2 GROUP BY car_class""", TRACK, season)
        leaders = await conn.fetch(
            """SELECT DISTINCT ON (r.car_class) r.car_class, r.time_display, c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2 ORDER BY r.car_class, r.time_ms ASC""", TRACK, season)
    lead = {r["car_class"]: r for r in leaders}
    out = [(r, lead.get(r["car_class"])) for r in rows]
    out.sort(key=lambda x: class_sort_key(x[0]["car_class"]))
    return out

async def get_car_class_bests(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT c.id, c.name_original, r.car_class, COUNT(*) as cnt, MIN(r.time_ms) as best_ms
               FROM results r JOIN cars c ON c.id=r.car_id WHERE r.track=$1 AND r.season=$2
               GROUP BY c.id, c.name_original, r.car_class""", TRACK, season)

async def set_result_class(result_id: int, car_class):
    if car_class is not None and car_class not in CLASSES:
        return False
    async with pool.acquire() as conn:
        res = await conn.execute("UPDATE results SET car_class=$1 WHERE id=$2", car_class, result_id)
    return res == "UPDATE 1"

async def get_unclassified_next(after_id: int = 0):
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT r.id, r.time_display, r.proof_file_id, r.proof_type, r.season,
                      c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.car_class IS NULL AND r.id > $2 ORDER BY r.id ASC LIMIT 1""", TRACK, after_id)
        total = await conn.fetchval("SELECT COUNT(*) FROM results WHERE track=$1 AND car_class IS NULL", TRACK)
    return row, int(total or 0)

async def get_daily_stats():
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT COUNT(*) as results_count, COUNT(DISTINCT user_id) as pilots_count, MIN(time_ms) as best_ms
               FROM results WHERE track=$1 AND season=$2 AND created_at >= NOW() - INTERVAL '24 hours'""",
            TRACK, SEASON_CURRENT)
        bests = await conn.fetch(
            """SELECT DISTINCT ON (r.car_class) r.car_class, r.time_display, c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2 AND r.created_at >= NOW() - INTERVAL '24 hours'
               ORDER BY r.car_class, r.time_ms ASC""", TRACK, SEASON_CURRENT)
        return row, sorted(bests, key=lambda r: class_sort_key(r["car_class"]))

async def build_daily_message() -> str:
    row, bests = await get_daily_stats()
    lines = [f"🏁 <b>Итоги суток — {TRACK}</b>\n<i>{SEASON_LABELS[SEASON_CURRENT]}</i>\n"]
    n = int(row["results_count"] or 0) if row else 0
    pilots = int(row["pilots_count"] or 0) if row else 0
    if n == 0:
        lines.append("За последние 24 часа результатов пока нет.")
        lines.append("\nБудь первым — добавь круг в @Racer_cpm2_bot ⏱")
    else:
        lines.append(f"• Результатов: <b>{n}</b>")
        lines.append(f"• Пилотов: <b>{pilots}</b>")
        if bests:
            lines.append("\n<b>Лучшее по классам:</b>")
            for b in bests:
                name = f"@{b['username']}" if b["username"] else b["full_name"]
                lines.append(f"{class_tag(b['car_class'])} <b>{b['time_display']}</b> — {b['car']}\n     👤 {name}")
        lines.append("")
        lines.append(random.choice(MOTIVATION_LINES))
        lines.append("\nЗапиши свой круг в @Racer_cpm2_bot")
    return "\n".join(lines)

async def send_daily_digest(bot: Bot):
    try:
        text = await build_daily_message()
        await bot.send_message(chat_id=DAILY_CHAT_ID, text=text, parse_mode="HTML", message_thread_id=DAILY_THREAD_ID)
        logger.info("Ежедневная рассылка отправлена")
    except Exception as e:
        logger.error("Ошибка рассылки: %s", e)

async def daily_broadcast_loop(bot: Bot):
    while True:
        now = datetime.now(DAILY_TZ)
        target = now.replace(hour=DAILY_HOUR, minute=DAILY_MINUTE, second=0, microsecond=0)
        if now >= target:
            target += timedelta(days=1)
        wait_sec = (target - now).total_seconds()
        logger.info("Следующая рассылка через %.0f сек (%s МСК)", wait_sec, target.strftime("%Y-%m-%d %H:%M"))
        await asyncio.sleep(wait_sec)
        await send_daily_digest(bot)
        await asyncio.sleep(60)

async def get_community_stats(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT COUNT(*) as results_count, COUNT(DISTINCT user_id) as pilots_count,
                      COUNT(DISTINCT car_id) as cars_count, MIN(time_ms) as best_ms,
                      AVG(time_ms)::BIGINT as avg_ms FROM results WHERE track=$1 AND season=$2""",
            TRACK, season)
        popular = await conn.fetchrow(
            """SELECT c.name_original, COUNT(r.id) as cnt FROM results r
               JOIN cars c ON c.id=r.car_id WHERE r.track=$1 AND r.season=$2
               GROUP BY c.id, c.name_original ORDER BY cnt DESC LIMIT 1""", TRACK, season)
        leader = await conn.fetchrow(
            """SELECT r.time_display, c.name_original as car, u.username, u.full_name
               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2 ORDER BY r.time_ms ASC LIMIT 1""", TRACK, season)
        return row, popular, leader

async def get_pilot_stats(user_id, season=None):
    async with pool.acquire() as conn:
        user = await conn.fetchrow("SELECT username, full_name FROM users WHERE telegram_id=$1", user_id)
        if season:
            results = await conn.fetch(
                """SELECT r.id, r.time_ms, r.time_display, c.name_original as car, r.created_at,
                          r.proof_file_id, r.proof_type, r.season, r.car_class
                   FROM results r JOIN cars c ON c.id=r.car_id
                   WHERE r.user_id=$1 AND r.track=$2 AND r.season=$3 ORDER BY r.time_ms ASC""",
                user_id, TRACK, season)
        else:
            results = await conn.fetch(
                """SELECT r.id, r.time_ms, r.time_display, c.name_original as car, r.created_at,
                          r.proof_file_id, r.proof_type, r.season, r.car_class
                   FROM results r JOIN cars c ON c.id=r.car_id
                   WHERE r.user_id=$1 AND r.track=$2 ORDER BY r.time_ms ASC""", user_id, TRACK)
        return user, results

async def get_all_cars(season=None):
    async with pool.acquire() as conn:
        if season:
            return await conn.fetch(
                """SELECT c.id, c.name_original, COUNT(r.id) as count, MIN(r.time_ms) as best_ms
                   FROM cars c LEFT JOIN results r ON r.car_id=c.id AND r.track=$1 AND r.season=$2
                   GROUP BY c.id, c.name_original ORDER BY best_ms ASC NULLS LAST, c.name_original""",
                TRACK, season)
        return await conn.fetch(
            """SELECT c.id, c.name_original, COUNT(r.id) as count, MIN(r.time_ms) as best_ms
               FROM cars c LEFT JOIN results r ON r.car_id=c.id AND r.track=$1
               GROUP BY c.id, c.name_original ORDER BY c.name_original""", TRACK)

async def get_car_details(car_id, season=None):
    async with pool.acquire() as conn:
        if season:
            return await conn.fetchrow(
                """SELECT c.*, COUNT(r.id) as results_count, MIN(r.time_ms) as best_ms
                   FROM cars c LEFT JOIN results r ON r.car_id=c.id AND r.track=$2 AND r.season=$3
                   WHERE c.id=$1 GROUP BY c.id""", car_id, TRACK, season)
        return await conn.fetchrow(
            """SELECT c.*, COUNT(r.id) as results_count, MIN(r.time_ms) as best_ms
               FROM cars c LEFT JOIN results r ON r.car_id=c.id AND r.track=$2
               WHERE c.id=$1 GROUP BY c.id""", car_id, TRACK)

async def get_car_results(car_id, season=None):
    async with pool.acquire() as conn:
        if season:
            return await conn.fetch(
                """SELECT r.id, r.time_ms, r.time_display, r.proof_file_id, r.proof_type, r.car_class,
                          u.username, u.full_name, u.telegram_id as user_id, r.created_at
                   FROM results r JOIN users u ON u.telegram_id=r.user_id
                   WHERE r.car_id=$1 AND r.track=$2 AND r.season=$3 ORDER BY r.time_ms ASC""",
                car_id, TRACK, season)
        return await conn.fetch(
            """SELECT r.id, r.time_ms, r.time_display, r.proof_file_id, r.proof_type, r.car_class,
                      u.username, u.full_name, u.telegram_id as user_id, r.created_at, r.season
               FROM results r JOIN users u ON u.telegram_id=r.user_id
               WHERE r.car_id=$1 AND r.track=$2 ORDER BY r.time_ms ASC""", car_id, TRACK)

async def update_car_info(car_id, photo_file_id=None, power_hp=None, torque_nm=None, transmission=None, drivetrain=None):
    async with pool.acquire() as conn:
        if photo_file_id is not None:
            await conn.execute("UPDATE cars SET photo_file_id=$1 WHERE id=$2", photo_file_id, car_id)
        if power_hp is not None:
            await conn.execute("UPDATE cars SET power_hp=$1 WHERE id=$2", power_hp, car_id)
        if torque_nm is not None:
            await conn.execute("UPDATE cars SET torque_nm=$1 WHERE id=$2", torque_nm, car_id)
        if transmission is not None:
            await conn.execute("UPDATE cars SET transmission=$1 WHERE id=$2", transmission, car_id)
        if drivetrain is not None:
            await conn.execute("UPDATE cars SET drivetrain=$1 WHERE id=$2", drivetrain, car_id)

async def delete_result(result_id, user_id=None):
    async with pool.acquire() as conn:
        async with conn.transaction():
            if user_id is not None:
                result = await conn.execute("DELETE FROM results WHERE id=$1 AND user_id=$2", result_id, user_id)
            else:
                result = await conn.execute("DELETE FROM results WHERE id=$1", result_id)
            deleted = result == "DELETE 1"
            if deleted:
                await conn.execute("DELETE FROM event_results WHERE result_id=$1", result_id)
            return deleted

async def delete_car(car_id):
    async with pool.acquire() as conn:
        await conn.execute("DELETE FROM event_results WHERE result_id IN (SELECT id FROM results WHERE car_id=$1)", car_id)
        res = await conn.execute("DELETE FROM results WHERE car_id=$1", car_id)
        deleted = int(res.split()[-1]) if res.startswith("DELETE") else 0
        await conn.execute("DELETE FROM cars WHERE id=$1", car_id)
        return deleted

# ================= Платный доступ (Telegram Stars) =================

def fmt_date(dt) -> str:
    return dt.astimezone(DAILY_TZ).strftime("%d.%m.%Y")

async def get_access_status(user_id: int):
    """('free'|'trial'|'paid'|'expired', дата). free — белый список и админы."""
    if await is_whitelisted(user_id):
        return "free", None
    async with pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO access (user_id, trial_until) VALUES ($1, NOW() + make_interval(days => $2)) "
            "ON CONFLICT (user_id) DO NOTHING", user_id, TRIAL_DAYS)
        row = await conn.fetchrow(
            "SELECT trial_until, paid_until, NOW() AS now FROM access WHERE user_id=$1", user_id)
    if row["paid_until"] and row["paid_until"] > row["now"]:
        return "paid", row["paid_until"]
    if row["trial_until"] > row["now"]:
        return "trial", row["trial_until"]
    last = max(t for t in (row["trial_until"], row["paid_until"]) if t)
    return "expired", last

def access_text(kind: str, until) -> str:
    if kind == "free":
        return "✅ У тебя бессрочный доступ."
    if kind == "trial":
        return (f"🎁 Пробный период до <b>{fmt_date(until)}</b>.\n"
                f"Потом добавление результатов — {PRICE_STARS} ⭐ за {PAID_DAYS} дней. Рейтинги и статистика всегда бесплатны.")
    if kind == "paid":
        return f"✅ Доступ оплачен до <b>{fmt_date(until)}</b>."
    return (f"⛔ Доступ закончился {fmt_date(until)}.\n"
            f"Рейтинги и статистика по-прежнему бесплатны. Чтобы добавлять результаты, оплати {PRICE_STARS} ⭐ на {PAID_DAYS} дней.")

def access_kb(kind: str) -> InlineKeyboardMarkup:
    rows = []
    if kind != "free":
        label = "⭐ Продлить" if kind == "paid" else "⭐ Оплатить"
        rows.append([InlineKeyboardButton(text=f"{label} · {PRICE_STARS} ⭐ на {PAID_DAYS} дн.", callback_data="pay")])
    rows.append([InlineKeyboardButton(text="🏠 Меню", callback_data="menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)

async def show_access(target):
    kind, until = await get_access_status(target.from_user.id)
    await show_screen(target, header("⭐", "Доступ") + "\n" + access_text(kind, until), access_kb(kind))

async def extend_access(conn, user_id: int, days: int):
    return await conn.fetchval(
        "INSERT INTO access (user_id, trial_until, paid_until) VALUES ($1, NOW(), NOW() + make_interval(days => $2)) "
        "ON CONFLICT (user_id) DO UPDATE SET paid_until = "
        "GREATEST(COALESCE(access.paid_until, NOW()), NOW()) + make_interval(days => $2) "
        "RETURNING paid_until", user_id, days)

@dp.message(Command("pay"))
async def cmd_pay(message: Message):
    if message.chat.type != "private":
        await message.answer("Оплата работает только в личной переписке с ботом: открой бота и напиши /pay.")
        return
    await show_access(message)

@dp.callback_query(F.data == "pay")
async def pay_cb(callback: CallbackQuery):
    if callback.message.chat.type != "private":
        await callback.answer("Оплата только в личке с ботом.", show_alert=True)
        return
    kind, _ = await get_access_status(callback.from_user.id)
    if kind == "free":
        await callback.answer("Тебе оплата не нужна.", show_alert=True)
        return
    await callback.message.answer_invoice(
        title=f"Доступ на {PAID_DAYS} дней",
        description=f"Добавление результатов в бота на {PAID_DAYS} дней. Рейтинги и статистика бесплатны.",
        payload="sub30",
        provider_token="",
        currency="XTR",
        prices=[LabeledPrice(label=f"Доступ на {PAID_DAYS} дней", amount=PRICE_STARS)],
    )
    await callback.answer()

@dp.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery):
    ok = query.invoice_payload == "sub30" and query.currency == "XTR" and query.total_amount == PRICE_STARS
    if ok:
        await query.answer(ok=True)
    else:
        await query.answer(ok=False, error_message="Счёт устарел. Запроси новый через /pay.")

@dp.message(F.successful_payment)
async def on_paid(message: Message, bot: Bot):
    sp = message.successful_payment
    uid = message.from_user.id
    await get_or_create_user(uid, message.from_user.username, message.from_user.full_name or "")
    async with pool.acquire() as conn:
        async with conn.transaction():
            pid = await conn.fetchval(
                "INSERT INTO payments (user_id, stars, days, charge_id) VALUES ($1,$2,$3,$4) "
                "ON CONFLICT (charge_id) DO NOTHING RETURNING id",
                uid, sp.total_amount, PAID_DAYS, sp.telegram_payment_charge_id)
            if pid is None:
                paid_until = None
            else:
                paid_until = await extend_access(conn, uid, PAID_DAYS)
    if pid is None:
        await message.answer("Этот платёж уже учтён.")
        return
    await message.answer(
        f"✅ Спасибо! Доступ оплачен до <b>{fmt_date(paid_until)}</b>.\nПлатёж №{pid}.",
        parse_mode="HTML", reply_markup=get_main_keyboard())
    name = ("@" + message.from_user.username) if message.from_user.username else message.from_user.full_name
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, f"💰 Оплата №{pid}: {name} (<code>{uid}</code>), {sp.total_amount} ⭐", parse_mode="HTML")
        except Exception as e:
            logger.warning("pay notify: %s", e)

@dp.message(Command("paysupport"))
async def cmd_paysupport(message: Message):
    admin = sorted(ADMIN_IDS)[0]
    await message.answer(
        f"Вопросы по оплате и возврат Stars: напиши <a href=\"tg://user?id={admin}\">администратору бота</a> "
        "и укажи номер платежа (он есть в сообщении об оплате).", parse_mode="HTML")

@dp.message(Command("terms"))
async def cmd_terms(message: Message):
    await message.answer(
        "<b>Условия</b>\n"
        f"• Первые {TRIAL_DAYS} дней добавлять результаты можно бесплатно.\n"
        f"• Дальше доступ к добавлению результатов — {PRICE_STARS} ⭐ за {PAID_DAYS} дней, продление вручную.\n"
        "• Рейтинги, статистика и поиск машин бесплатны всегда.\n"
        "• Оплата — цифровая услуга в Telegram Stars. Возврат возможен по запросу, см. /paysupport.",
        parse_mode="HTML")

@dp.message(Command("grant"))
async def cmd_grant(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 3 or not args[1].lstrip("-").isdigit() or not args[2].isdigit() or not (0 < int(args[2]) <= 3650):
        await message.answer("Использование: <code>/grant TELEGRAM_ID ДНИ</code>", parse_mode="HTML")
        return
    async with pool.acquire() as conn:
        until = await extend_access(conn, int(args[1]), int(args[2]))
    await message.answer(f"✅ Доступ для <code>{args[1]}</code> до {fmt_date(until)}.", parse_mode="HTML")

@dp.message(Command("payments"))
async def cmd_payments(message: Message):
    if not is_admin(message.from_user.id):
        return
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT p.id, p.user_id, p.stars, p.refunded, p.created_at, u.username, u.full_name "
            "FROM payments p LEFT JOIN users u ON u.telegram_id=p.user_id ORDER BY p.id DESC LIMIT 15")
        total = await conn.fetchval("SELECT COALESCE(SUM(stars),0) FROM payments WHERE NOT refunded")
    if not rows:
        await message.answer("Платежей пока нет.")
        return
    lines = [f"💰 <b>Платежи</b> (всего без возвратов: {total} ⭐)\n"]
    for r in rows:
        name = ("@" + r["username"]) if r["username"] else (r["full_name"] or str(r["user_id"]))
        mark = " ↩️ возврат" if r["refunded"] else ""
        lines.append(f"№{r['id']} · {fmt_date(r['created_at'])} · {name} · {r['stars']} ⭐{mark}")
    lines.append("\nВернуть: <code>/refund НОМЕР</code>")
    await message.answer("\n".join(lines), parse_mode="HTML")

@dp.message(Command("refund"))
async def cmd_refund(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    args = (message.text or "").split()
    if len(args) != 2 or not args[1].isdigit():
        await message.answer("Использование: <code>/refund НОМЕР_ПЛАТЕЖА</code>", parse_mode="HTML")
        return
    async with pool.acquire() as conn:
        p = await conn.fetchrow("SELECT * FROM payments WHERE id=$1", int(args[1]))
    if not p:
        await message.answer("Платёж не найден.")
        return
    if p["refunded"]:
        await message.answer("Этот платёж уже возвращён.")
        return
    try:
        await bot.refund_star_payment(user_id=p["user_id"], telegram_payment_charge_id=p["charge_id"])
    except Exception as e:
        await message.answer(f"Telegram не вернул платёж: {e}")
        return
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE payments SET refunded=TRUE WHERE id=$1", p["id"])
            await conn.execute(
                "UPDATE access SET paid_until = paid_until - make_interval(days => $2) WHERE user_id=$1 AND paid_until IS NOT NULL",
                p["user_id"], p["days"])
    await message.answer(f"✅ Платёж №{p['id']} возвращён ({p['stars']} ⭐), срок доступа уменьшен на {p['days']} дн.")
    try:
        await bot.send_message(p["user_id"], f"↩️ Платёж №{p['id']} возвращён ({p['stars']} ⭐).")
    except Exception as e:
        logger.warning("refund notify: %s", e)

@dp.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    await get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name or "")
    text = (
        f"Привет, {message.from_user.first_name}! 🏁\n\n"
        f"Бот статистики <b>{TRACK}</b> (CPM2).\n"
        f"Текущий сезон: <b>{SEASON_LABELS[SEASON_CURRENT]}</b>\n\n"
        "/add — добавить результат\n/top — топ\n/pilots — пилоты\n"
        "/my — мои результаты\n/cars — машины\n/stats — статистика\n/menu — меню\n/help — помощь\n/cancel — отмена\n\n"
        "Формат времени: <code>5:23.456</code>"
    )
    if is_admin(message.from_user.id):
        text += "\n\n🔧 Админ: /editcar /delcar /delresult /classify /setclass /grant /payments /refund /testdaily /testweekly /allow /deny /allows /event_announce"
    kind, until = await get_access_status(message.from_user.id)
    if kind != "free":
        text += "\n\n" + access_text(kind, until)
    await message.answer(text, parse_mode="HTML", reply_markup=get_main_keyboard())
    if kind == "expired":
        await message.answer("Оформить доступ:", reply_markup=access_kb(kind))

@dp.message(Command("cancel"))
@dp.message(F.text.casefold() == "отмена")
async def cmd_cancel(message: Message, state: FSMContext):
    if await state.get_state() is None:
        await message.answer("Нечего отменять.", reply_markup=get_main_keyboard())
        return
    await state.clear()
    await message.answer("Ок, отменил.", reply_markup=get_main_keyboard())

@dp.message(Command("testdaily"))
async def cmd_testdaily(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        await message.answer("⛔ Только для админов.")
        return
    await send_daily_digest(bot)
    await message.answer("daily ok")

@dp.message(Command("testweekly"))
async def cmd_testweekly(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    await send_weekly_digest(bot)
    await message.answer("weekly ok")

@dp.message(Command("allow"))
async def cmd_allow(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip().lstrip("-").isdigit():
        await message.answer("Использование: <code>/allow TELEGRAM_ID</code>", parse_mode="HTML")
        return
    uid = int(args[1].strip())
    await whitelist_add(uid, message.from_user.id)
    await message.answer(f"✅ <code>{uid}</code> добавлен.", parse_mode="HTML")

@dp.message(Command("deny"))
async def cmd_deny(message: Message):
    if not is_admin(message.from_user.id):
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip().lstrip("-").isdigit():
        await message.answer("Использование: <code>/deny TELEGRAM_ID</code>", parse_mode="HTML")
        return
    uid = int(args[1].strip())
    if uid in ADMIN_IDS:
        await message.answer("Админа нельзя убрать.")
        return
    ok = await whitelist_remove(uid)
    await message.answer(f"✅ Убран." if ok else "Не был в списке.")

@dp.message(Command("allows"))
async def cmd_allows(message: Message):
    if not is_admin(message.from_user.id):
        return
    rows = await whitelist_list()
    if not rows:
        await message.answer("Список пуст.")
        return
    lines = ["<b>Пилоты</b>\n"] + [f"• <code>{r['telegram_id']}</code>" for r in rows]
    await message.answer("\n".join(lines), parse_mode="HTML")

async def start_add(target, state: FSMContext):
    uid = target.from_user.id
    kind, until = await get_access_status(uid)
    if kind == "expired":
        await show_screen(target, header("⭐", "Нужен доступ") + "\n" + access_text(kind, until), access_kb(kind))
        return
    await state.set_state(AddResult.choosing_car_source)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Выбрать из списка", callback_data="add_pick_car")],
        [InlineKeyboardButton(text="✏️ Новый автомобиль", callback_data="add_new_car")],
        home_row(),
    ])
    await show_screen(
        target,
        f"Добавление результата\nСезон: <b>{SEASON_LABELS[SEASON_CURRENT]}</b>\n\nКак указать машину?\n/cancel — отмена.",
        kb)

@dp.message(Command("add"))
@dp.message(F.text == "➕ Добавить результат")
async def cmd_add(message: Message, state: FSMContext):
    await start_add(message, state)

def class_pick_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=c, callback_data=f"cls:{c}") for c in CLASSES[:4]],
        [InlineKeyboardButton(text=c, callback_data=f"cls:{c}") for c in CLASSES[4:]],
    ])

def class_prompt(prefix: str, car_name: str) -> str:
    return (f"{prefix}: <b>{car_name}</b>\nСезон: <b>{SEASON_LABELS[SEASON_CURRENT]}</b>\n\n"
            "Выбери <b>класс</b> машины — такой, как он показан в лидерборде Нюрбургринга "
            "(класс зависит от мощности двигателя).\n/cancel — отмена.")

@dp.callback_query(F.data == "add_new_car")
async def add_new_car_start(callback: CallbackQuery, state: FSMContext):
    await state.set_state(AddResult.waiting_for_car)
    await callback.message.edit_text(
        "Введи название машины:\nПример: <code>Porsche 911 GT3</code>\n/cancel — отмена.",
        parse_mode="HTML")
    await callback.answer()

async def get_pick_cars(user_id: int):
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT c.id, c.name_original,
                      MAX(r.created_at) FILTER (WHERE r.user_id=$1) AS last_used
               FROM cars c LEFT JOIN results r ON r.car_id=c.id
               GROUP BY c.id, c.name_original
               ORDER BY last_used DESC NULLS LAST, c.name_original""", user_id)

async def render_pick_page(callback: CallbackQuery, page: int):
    rows = await get_pick_cars(callback.from_user.id)
    chunk, page, pages = page_slice(rows, page)
    buttons = [[InlineKeyboardButton(text=r["name_original"][:60], callback_data=f"pick_car:{r['id']}")] for r in chunk]
    buttons += nav_row("addpick", page, pages)
    buttons.append([InlineKeyboardButton(text="✏️ Новый автомобиль", callback_data="add_new_car")])
    await callback.message.edit_text("Выбери машину (твои последние — сверху):",
                                     reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@dp.callback_query(F.data == "add_pick_car")
async def add_pick_car_list(callback: CallbackQuery, state: FSMContext):
    rows = await get_all_cars()
    if not rows:
        await state.set_state(AddResult.waiting_for_car)
        await callback.message.edit_text("Машин пока нет. Введи название:\n/cancel — отмена.")
        await callback.answer()
        return
    await render_pick_page(callback, 0)

@dp.callback_query(F.data.startswith("addpick:"))
async def add_pick_page(callback: CallbackQuery):
    await render_pick_page(callback, parse_page(callback.data))

@dp.callback_query(F.data == "noop")
async def noop_cb(callback: CallbackQuery):
    await callback.answer()

@dp.callback_query(F.data.startswith("pick_car:"))
async def add_pick_car_selected(callback: CallbackQuery, state: FSMContext):
    car_id = int(callback.data.split(":")[1])
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name_original FROM cars WHERE id=$1", car_id)
    if not row:
        await callback.answer("Не найдена", show_alert=True)
        return
    await state.update_data(car_id=car_id, car_name=row["name_original"])
    await state.set_state(AddResult.choosing_class)
    await callback.message.edit_text(
        class_prompt("Выбрана", row["name_original"]), parse_mode="HTML", reply_markup=class_pick_kb())
    await callback.answer()

@dp.message(AddResult.waiting_for_car)
async def process_car(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Нужен текст.\n/cancel — отмена.")
        return
    car_name = message.text.strip()
    if len(car_name) < 2 or not normalize_car_name(car_name):
        await message.answer("Некорректное название.\n/cancel — отмена.")
        return
    similar = await find_similar_cars(normalize_car_name(car_name))
    good = [(c, s) for c, s in similar if s >= 85]
    if good:
        await state.update_data(pending_car_name=car_name)
        buttons = [[InlineKeyboardButton(text=f"{c['name_original']} ({s}%)", callback_data=f"use_car:{c['id']}")] for c, s in good[:4]]
        buttons.append([InlineKeyboardButton(text="➕ Создать новую", callback_data="create_new_car")])
        await state.set_state(AddResult.confirming_car)
        await message.answer(f"Похожие для «{car_name}»:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    else:
        car_id, final_name, is_new = await get_or_create_car(car_name)
        await state.update_data(car_id=car_id, car_name=final_name)
        await state.set_state(AddResult.choosing_class)
        prefix = "Создана" if is_new else "Выбрана"
        await message.answer(class_prompt(prefix, final_name), parse_mode="HTML", reply_markup=class_pick_kb())

@dp.callback_query(F.data.startswith("use_car:"))
async def use_existing_car(callback: CallbackQuery, state: FSMContext):
    car_id = int(callback.data.split(":")[1])
    async with pool.acquire() as conn:
        row = await conn.fetchrow("SELECT name_original FROM cars WHERE id=$1", car_id)
    if not row:
        await callback.answer("Не найдена", show_alert=True)
        return
    await state.update_data(car_id=car_id, car_name=row["name_original"])
    await state.set_state(AddResult.choosing_class)
    await callback.message.edit_text(
        class_prompt("Выбрана", row["name_original"]), parse_mode="HTML", reply_markup=class_pick_kb())
    await callback.answer()

@dp.callback_query(F.data == "create_new_car")
async def create_new_car(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    car_id, final_name, _ = await get_or_create_car(data.get("pending_car_name", "Unknown"))
    await state.update_data(car_id=car_id, car_name=final_name)
    await state.set_state(AddResult.choosing_class)
    await callback.message.edit_text(
        class_prompt("Создана", final_name), parse_mode="HTML", reply_markup=class_pick_kb())
    await callback.answer()

@dp.callback_query(AddResult.choosing_class, F.data.startswith("cls:"))
async def class_chosen(callback: CallbackQuery, state: FSMContext):
    c = callback.data.split(":", 1)[1]
    if c not in CLASSES:
        await callback.answer("?")
        return
    data = await state.get_data()
    await state.update_data(car_class=c)
    await state.set_state(AddResult.waiting_for_time)
    await callback.message.edit_text(
        f"🏎 <b>{data.get('car_name', '')}</b> · класс <b>{c}</b>\nСезон: <b>{SEASON_LABELS[SEASON_CURRENT]}</b>\n\n"
        "Введи время:\nПример: <code>5:23.456</code>\n/cancel — отмена.", parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data.startswith("cls:"))
async def class_stale(callback: CallbackQuery):
    await callback.answer("Кнопка устарела. Начни заново: /add", show_alert=True)

@dp.message(AddResult.choosing_class)
async def class_need_button(message: Message):
    await message.answer("Выбери класс кнопкой выше.\n/cancel — отмена.")

@dp.message(AddResult.waiting_for_time)
async def process_time(message: Message, state: FSMContext):
    if not message.text:
        await message.answer("Нужен текст времени.\n/cancel — отмена.")
        return
    time_ms = parse_time(message.text)
    if time_ms is None:
        await message.answer("Не принял время. Формат <code>5:23.456</code>, диапазон 2:00–30:00.\n/cancel — отмена.", parse_mode="HTML")
        return
    await state.update_data(time_ms=time_ms, time_display=format_time(time_ms))
    await state.set_state(AddResult.waiting_for_proof)
    await message.answer(
        "Отправь <b>фото или видео</b> доказательства.\n\n"
        "📸 Сделай скриншот <b>у лидерборда Нюрбургринга</b> — на нём видны класс машины и время. "
        "Так класс будет подтверждён.\n/cancel — отмена.", parse_mode="HTML")

# disabled old photo
async def process_proof_photo_old(message: Message, state: FSMContext):
    data = await state.get_data()
    await get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name or "")
    await add_result(message.from_user.id, data["car_id"], data["time_ms"], data["time_display"], message.photo[-1].file_id, "photo")
    await state.clear()
    facts = await build_result_facts(data["time_ms"])
    await message.answer(
        f"✅ Сохранено!\n🏎 <b>{data['car_name']}</b>\n⏱ {data['time_display']}\n"
        f"📂 {SEASON_LABELS[SEASON_CURRENT]}\n📎 фото{facts}",
        parse_mode="HTML", reply_markup=get_main_keyboard())

# disabled old video
async def process_proof_video_old(message: Message, state: FSMContext):
    data = await state.get_data()
    await get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name or "")
    await add_result(message.from_user.id, data["car_id"], data["time_ms"], data["time_display"], message.video.file_id, "video")
    await state.clear()
    facts = await build_result_facts(data["time_ms"])
    await message.answer(
        f"✅ Сохранено!\n🏎 <b>{data['car_name']}</b>\n⏱ {data['time_display']}\n"
        f"📂 {SEASON_LABELS[SEASON_CURRENT]}\n📎 видео{facts}",
        parse_mode="HTML", reply_markup=get_main_keyboard())

@dp.message(AddResult.waiting_for_proof)
async def process_proof_invalid(message: Message, state: FSMContext):
    await message.answer("Нужно фото или видео.\n/cancel — отмена.")

def home_row():
    return [InlineKeyboardButton(text="🏠 Меню", callback_data="menu")]

def you_mark(row, target) -> str:
    return "  ← вы" if row["user_id"] == target.from_user.id else ""

async def show_screen(target, text: str, kb):
    """Сообщение: отправить новое. Нажатие кнопки: поправить то же сообщение на месте."""
    if isinstance(target, Message):
        await target.answer(text, parse_mode="HTML", reply_markup=kb)
        return
    m = target.message
    try:
        if m is not None and getattr(m, "text", None) is not None:
            await m.edit_text(text, parse_mode="HTML", reply_markup=kb)
        else:
            await m.answer(text, parse_mode="HTML", reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" not in str(e).lower():
            raise
    await target.answer()

def menu_text() -> str:
    return header("🏎", f"CPM2 · {TRACK}", SEASON_LABELS[SEASON_CURRENT]) + "\nВыбери раздел:"

def menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить результат", callback_data="m_add")],
        [InlineKeyboardButton(text="🏆 Топ", callback_data="m_top"),
         InlineKeyboardButton(text="👤 Пилоты", callback_data="m_pilots")],
        [InlineKeyboardButton(text="🏎 Машины", callback_data="m_cars"),
         InlineKeyboardButton(text="📋 Мои", callback_data="m_my")],
        [InlineKeyboardButton(text="📊 Статистика", callback_data="m_stats"),
         InlineKeyboardButton(text="⭐ Доступ", callback_data="m_access")],
    ])

@dp.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(menu_text(), parse_mode="HTML", reply_markup=menu_kb())

@dp.callback_query(F.data == "menu")
async def menu_cb(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_screen(callback, menu_text(), menu_kb())

@dp.callback_query(F.data.in_({"m_add", "m_top", "m_pilots", "m_cars", "m_my", "m_stats", "m_access"}))
async def menu_action_cb(callback: CallbackQuery, state: FSMContext):
    a = callback.data
    empty_kb = InlineKeyboardMarkup(inline_keyboard=[home_row()])
    if a == "m_add":
        await start_add(callback, state)
    elif a == "m_top":
        await class_menu(callback, "top", SEASON_CURRENT)
    elif a == "m_pilots":
        await class_menu(callback, "pilots", SEASON_CURRENT)
    elif a == "m_cars":
        res = await build_cars_page(0)
        if res is None:
            await show_screen(callback, "Пока нет машин в текущем сезоне.", empty_kb)
        else:
            await show_screen(callback, res[0], res[1])
    elif a == "m_my":
        res = await build_my_screen(callback.from_user.id)
        if res is None:
            await show_screen(callback, "У тебя пока нет результатов.", empty_kb)
        else:
            await show_screen(callback, res[0], res[1])
    elif a == "m_access":
        await show_access(callback)
    else:
        text = await build_stats_text()
        await show_screen(callback, text or f"Пока нет данных («{SEASON_LABELS[SEASON_CURRENT]}»).", empty_kb)

def other_season(season: str) -> str:
    return SEASON_LEGACY if season == SEASON_CURRENT else SEASON_CURRENT

async def class_menu(target, kind: str, season: str):
    counts = await get_class_counts(season)
    label = SEASON_LABELS.get(season, season)
    head = f"🏆 <b>Топ — {TRACK}</b>" if kind == "top" else f"👤 <b>Пилоты — {TRACK}</b>"
    text = f"{head}\n<i>{label}</i>\n\nВыбери класс:"
    if not sum(counts.values()):
        text = f"{head}\n<i>{label}</i>\n\nПока пусто."
    row1 = [InlineKeyboardButton(text=f"{c} · {counts.get(c, 0)}", callback_data=f"{kind}_cls:{c}:{season}") for c in CLASSES[:4]]
    row2 = [InlineKeyboardButton(text=f"{c} · {counts.get(c, 0)}", callback_data=f"{kind}_cls:{c}:{season}") for c in CLASSES[4:]]
    rows = [row1, row2]
    if counts.get(None):
        rows.append([InlineKeyboardButton(text=f"Без класса · {counts[None]}", callback_data=f"{kind}_cls:none:{season}")])
    rows.append([InlineKeyboardButton(text="🌐 Все классы вместе", callback_data=f"{kind}_cls:all:{season}")])
    rows.append([InlineKeyboardButton(text=f"📂 {SEASON_LABELS[other_season(season)]}", callback_data=f"{kind}_menu:{other_season(season)}")])
    rows.append(home_row())
    await show_screen(target, text, InlineKeyboardMarkup(inline_keyboard=rows))

def medal_line(i: int) -> str:
    return {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")

async def send_top(target, season: str, car_class: str = "all"):
    rows = await get_top(15, season=season, car_class=car_class)
    label = SEASON_LABELS.get(season, season)
    head = f"🏆 <b>Топ — {TRACK}</b>\n<i>{label} · {class_title(car_class)}</i>\n"
    if not rows:
        text = head + "\nПока пусто."
    else:
        lines = [head]
        for i, row in enumerate(rows, 1):
            name = f"@{row['username']}" if row["username"] else row["full_name"]
            tag = f"{class_tag(row['car_class'])} " if car_class == "all" else ""
            lines.append(f"{medal_line(i)} {tag}<code>{row['time_display']}</code> · {row['car']} · {name}{you_mark(row, target)}")
        text = "\n".join(lines)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"📂 {SEASON_LABELS[other_season(season)]}", callback_data=f"top_cls:{car_class}:{other_season(season)}")],
        [InlineKeyboardButton(text="« Назад", callback_data=f"top_menu:{season}")],
        home_row(),
    ])
    await show_screen(target, text, kb)

@dp.message(Command("top"))
@dp.message(F.text == "🏆 Топ")
async def cmd_top(message: Message):
    await class_menu(message, "top", SEASON_CURRENT)

@dp.callback_query(F.data.startswith("top_menu:"))
@dp.callback_query(F.data.startswith("top_season:"))
async def top_menu_cb(callback: CallbackQuery):
    season = callback.data.split(":", 1)[1]
    if season not in SEASON_LABELS:
        await callback.answer("?")
        return
    await class_menu(callback, "top", season)

@dp.callback_query(F.data.startswith("top_cls:"))
async def top_cls_cb(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 3 or not valid_class_arg(parts[1]) or parts[2] not in SEASON_LABELS:
        await callback.answer("?")
        return
    await send_top(callback, parts[2], parts[1])

async def send_pilots(target, season: str, car_class: str = "all"):
    rows = await get_pilots_ranking_sorted(15, season=season, car_class=car_class)
    label = SEASON_LABELS.get(season, season)
    head = f"👤 <b>Пилоты — {TRACK}</b>\n<i>{label} · {class_title(car_class)} · 1 лучший</i>\n"
    kb_rows = []
    if not rows:
        text = head + "\nПока пусто."
    else:
        lines = [head]
        for i, row in enumerate(rows, 1):
            name = f"@{row['username']}" if row["username"] else row["full_name"]
            tag = f"{class_tag(row['car_class'])} " if car_class == "all" else ""
            lines.append(f"{medal_line(i)} {tag}<code>{row['time_display']}</code> · {row['car']} · {name}{you_mark(row, target)}")
        text = "\n".join(lines)
        kb_rows.append([InlineKeyboardButton(text="ℹ️ Подробнее о пилоте", callback_data=f"show_pilots_list:{car_class}:{season}")])
    kb_rows.append([InlineKeyboardButton(text=f"📂 {SEASON_LABELS[other_season(season)]}", callback_data=f"pilots_cls:{car_class}:{other_season(season)}")])
    kb_rows.append([InlineKeyboardButton(text="« Назад", callback_data=f"pilots_menu:{season}")])
    kb_rows.append(home_row())
    await show_screen(target, text, InlineKeyboardMarkup(inline_keyboard=kb_rows))

@dp.message(Command("pilots"))
@dp.message(F.text == "👤 Пилоты")
async def cmd_pilots(message: Message):
    await class_menu(message, "pilots", SEASON_CURRENT)

@dp.callback_query(F.data.startswith("pilots_menu:"))
@dp.callback_query(F.data.startswith("pilots_season:"))
async def pilots_menu_cb(callback: CallbackQuery):
    season = callback.data.split(":", 1)[1]
    if season not in SEASON_LABELS:
        await callback.answer("?")
        return
    await class_menu(callback, "pilots", season)

@dp.callback_query(F.data.startswith("pilots_cls:"))
async def pilots_cls_cb(callback: CallbackQuery):
    parts = callback.data.split(":")
    if len(parts) != 3 or not valid_class_arg(parts[1]) or parts[2] not in SEASON_LABELS:
        await callback.answer("?")
        return
    await send_pilots(callback, parts[2], parts[1])

@dp.callback_query(F.data.startswith("show_pilots_list"))
async def show_pilots_list(callback: CallbackQuery):
    season, car_class = SEASON_CURRENT, "all"
    for p in callback.data.split(":")[1:]:
        if p in SEASON_LABELS:
            season = p
        elif valid_class_arg(p):
            car_class = p
    rows = await get_pilots_ranking_sorted(30, season=season, car_class=car_class)
    if not rows:
        await callback.answer("Нет пилотов", show_alert=True)
        return
    buttons = []
    for row in rows:
        name = f"@{row['username']}" if row["username"] else (row["full_name"] or str(row["user_id"]))
        tag = f"{class_tag(row['car_class'])} " if car_class == "all" else ""
        buttons.append([InlineKeyboardButton(text=f"ℹ️ {name} — {tag}{row['time_display']}"[:60], callback_data=f"pilot_info:{row['user_id']}")])
    buttons.append([InlineKeyboardButton(text="« К рейтингу", callback_data=f"pilots_cls:{car_class}:{season}")])
    buttons.append(home_row())
    await callback.message.edit_text("Выбери пилота:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@dp.callback_query(F.data == "close_menu")
async def close_menu(callback: CallbackQuery):
    await callback.message.delete()
    await callback.answer()

@dp.callback_query(F.data.startswith("pilot_info:"))
async def show_pilot_info(callback: CallbackQuery):
    user_id = int(callback.data.split(":")[1])
    user, results_cur = await get_pilot_stats(user_id, season=SEASON_CURRENT)
    _, results_all = await get_pilot_stats(user_id, season=None)
    if not user:
        await callback.answer("Не найден", show_alert=True)
        return
    name = f"@{user['username']}" if user["username"] else user["full_name"]
    lines = [f"👤 <b>{name}</b>\n", f"<i>{SEASON_LABELS[SEASON_CURRENT]}</i>"]
    if results_cur:
        lines.append("Лучшее по классам:")
        seen = set()
        for r in sorted(results_cur, key=lambda r: (class_sort_key(r["car_class"]), r["time_ms"])):
            if r["car_class"] in seen:
                continue
            seen.add(r["car_class"])
            leader_ms = await get_leader_time_ms(SEASON_CURRENT, r["car_class"] or "none")
            delta_text = ""
            if leader_ms is not None:
                delta = r["time_ms"] - leader_ms
                delta_text = " — 🏆 лидер класса" if delta == 0 else f" — до лидера +{delta/1000:.3f} с"
            lines.append(f"{class_tag(r['car_class'])} <b>{r['time_display']}</b> — {r['car']}{delta_text}")
        lines.append(f"\n📊 В сезоне: <b>{len(results_cur)}</b>")
    else:
        lines.append("Нет результатов в текущем сезоне.")
    lines.append(f"\n📂 Всего за всё время: <b>{len(results_all)}</b>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📋 Подробнее", callback_data=f"pilot_results:{user_id}")],
        [InlineKeyboardButton(text="« Назад", callback_data=f"pilots_menu:{SEASON_CURRENT}")],
        home_row(),
    ])
    await show_screen(callback, "\n".join(lines), kb)

@dp.callback_query(F.data.startswith("pilot_results:"))
async def show_pilot_results_list(callback: CallbackQuery):
    user_id = int(callback.data.split(":")[1])
    user, results = await get_pilot_stats(user_id, season=None)
    if not user or not results:
        await callback.answer("Нет результатов", show_alert=True)
        return
    results = sorted(results, key=lambda r: (class_sort_key(r["car_class"]), r["time_ms"]))
    name = f"@{user['username']}" if user["username"] else user["full_name"]
    lines = [f"📋 <b>{name}</b>\n"]
    for i, r in enumerate(results, 1):
        season_mark = "🆕" if r.get("season") == SEASON_CURRENT else "📂"
        mark = " 📎" if r.get("proof_file_id") else ""
        lines.append(f"{i}. {season_mark} {class_tag(r['car_class'])} <b>{r['time_display']}</b> — {r['car']}{mark}")
    buttons = []
    for r in results:
        if r.get("proof_file_id"):
            buttons.append([InlineKeyboardButton(text=f"📎 {class_tag(r['car_class'])} {r['time_display']} — {r['car']}"[:60], callback_data=f"view_proof:{r['id']}")])
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data=f"pilot_info:{user_id}")])
    buttons.append(home_row())
    text = "\n".join(lines)
    if len(text) > 3500:
        text = "\n".join(lines[:40]) + f"\n… ещё {len(results)-40}"
    await show_screen(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))

async def build_stats_text():
    row, popular, _leader = await get_community_stats(SEASON_CURRENT)
    if not row or row["results_count"] == 0:
        return None
    lines = [header("📊", f"Статистика — {TRACK}", SEASON_LABELS[SEASON_CURRENT])]
    lines.append(f"👤 Пилотов: <b>{row['pilots_count']}</b>")
    lines.append(f"🏁 Результатов: <b>{row['results_count']}</b>")
    lines.append(f"🏎 Машин: <b>{row['cars_count']}</b>")
    if popular:
        lines.append(f"🔥 Популярная: <b>{popular['name_original']}</b> ({popular['cnt']})")
    summary = await get_class_summary(SEASON_CURRENT)
    if summary:
        lines.append("\n<b>По классам:</b>")
        for s_row, lead in summary:
            lines.append(f"\n<b>{class_title(s_row['car_class'])}</b>: {s_row['cnt']} рез., {s_row['pilots']} пил.")
            if lead:
                name = f"@{lead['username']}" if lead["username"] else lead["full_name"]
                lines.append(f"👑 {name} — <code>{lead['time_display']}</code> ({lead['car']})")
    return "\n".join(lines)

@dp.message(Command("stats"))
@dp.message(F.text == "📊 Статистика")
async def cmd_stats(message: Message):
    text = await build_stats_text()
    if text is None:
        await message.answer(f"Пока нет данных («{SEASON_LABELS[SEASON_CURRENT]}»).")
        return
    await message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=[home_row()]))

async def build_my_screen(user_id: int):
    rows = await get_user_results(user_id)
    if not rows:
        return None
    lines = [header("📋", "Мои результаты", TRACK)]
    for i, r in enumerate(rows, 1):
        sm = "🆕" if r.get("season") == SEASON_CURRENT else "📂"
        lines.append(f"{i}. {sm} {class_tag(r['car_class'])} <code>{r['time_display']}</code> · {r['car']}")
    text = "\n".join(lines)
    if len(text) > 3500:
        text = "\n".join(lines[:40]) + f"\n… ещё {len(rows)-40}"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📎 Доказательство", callback_data="show_proof_list"),
         InlineKeyboardButton(text="🗑 Удалить", callback_data="show_delete_list")],
        home_row(),
    ])
    return text, kb

@dp.message(Command("my"))
@dp.message(F.text == "📋 Мои результаты")
async def cmd_my(message: Message):
    res = await build_my_screen(message.from_user.id)
    if res is None:
        await message.answer("У тебя пока нет результатов.")
        return
    await message.answer(res[0], parse_mode="HTML", reply_markup=res[1])

@dp.callback_query(F.data == "show_delete_list")
async def show_delete_list(callback: CallbackQuery):
    rows = await get_user_results(callback.from_user.id)
    if not rows:
        await callback.answer("Пусто", show_alert=True)
        return
    buttons = [[InlineKeyboardButton(text=f"🗑 {class_tag(r['car_class'])} {r['time_display']} — {r['car']}"[:60], callback_data=f"del_my:{r['id']}")] for r in rows]
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data="back_to_my")])
    await callback.message.edit_text("Удалить:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

@dp.callback_query(F.data == "back_to_my")
async def back_to_my(callback: CallbackQuery):
    res = await build_my_screen(callback.from_user.id)
    if res is None:
        await show_screen(callback, "Результатов нет.", InlineKeyboardMarkup(inline_keyboard=[home_row()]))
        return
    await show_screen(callback, res[0], res[1])

@dp.callback_query(F.data == "show_proof_list")
async def show_proof_list(callback: CallbackQuery):
    rows = await get_user_results(callback.from_user.id)
    if not rows:
        await callback.answer("Пусто", show_alert=True)
        return
    buttons = []
    for r in rows:
        has = "📎" if r["proof_file_id"] else "—"
        buttons.append([InlineKeyboardButton(text=f"{has} {class_tag(r['car_class'])} {r['time_display']} — {r['car']}"[:60], callback_data=f"view_proof:{r['id']}")])
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data="back_to_my")])
    await callback.message.edit_text("Доказательство:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await callback.answer()

def proof_caption(row) -> str:
    name = f"@{row['username']}" if row["username"] else row["full_name"]
    cap = f"📎 {class_tag(row['car_class'])} {row['time_display']} — {row['car']}\n👤 {name}"
    return cap

def class_edit_kb(result_id: int, current) -> InlineKeyboardMarkup:
    def b(c):
        return InlineKeyboardButton(text=("✅ " if c == current else "") + c, callback_data=f"setcls:{result_id}:{c}")
    return InlineKeyboardMarkup(inline_keyboard=[
        [b(c) for c in CLASSES[:4]],
        [b(c) for c in CLASSES[4:]],
        [InlineKeyboardButton(text=("✅ " if not current else "") + "Без класса", callback_data=f"setcls:{result_id}:none")],
    ])

@dp.callback_query(F.data.startswith("view_proof:"))
async def view_proof(callback: CallbackQuery):
    row = await get_result_by_id(int(callback.data.split(":")[1]))
    if not row or not row["proof_file_id"]:
        await callback.answer("Нет доказательства", show_alert=True)
        return
    caption = proof_caption(row)
    kb = None
    if is_admin(callback.from_user.id):
        caption += f"\n🆔 {row['id']} · админ: выбери класс"
        kb = class_edit_kb(row["id"], row["car_class"])
    if row["proof_type"] == "video":
        await callback.message.answer_video(video=row["proof_file_id"], caption=caption, reply_markup=kb)
    else:
        await callback.message.answer_photo(photo=row["proof_file_id"], caption=caption, reply_markup=kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("setcls:"))
async def admin_setcls_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Только админ", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not (parts[2] in CLASSES or parts[2] == "none"):
        await callback.answer("?")
        return
    rid = int(parts[1])
    new_class = None if parts[2] == "none" else parts[2]
    if not await set_result_class(rid, new_class):
        await callback.answer("Не найден", show_alert=True)
        return
    row = await get_result_by_id(rid)
    try:
        await callback.message.edit_caption(
            caption=proof_caption(row) + f"\n🆔 {rid} · админ: выбери класс",
            reply_markup=class_edit_kb(rid, new_class))
    except Exception as e:
        logger.warning("setcls edit: %s", e)
    await callback.answer(f"Класс: {new_class or 'без класса'}")

@dp.message(Command("setclass"))
async def cmd_setclass(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔")
        return
    args = (message.text or "").split()
    ok_arg = len(args) == 3 and args[1].isdigit() and (args[2].upper() in CLASSES or args[2].lower() == "none")
    if not ok_arg:
        await message.answer("Использование: <code>/setclass ID КЛАСС</code>\nКласс: A B C D S U F1 или none.\n"
                             "ID виден в подписи доказательства (для админа).", parse_mode="HTML")
        return
    new_class = None if args[2].lower() == "none" else args[2].upper()
    ok = await set_result_class(int(args[1]), new_class)
    await message.answer(f"✅ Результат {args[1]}: класс {new_class or 'без класса'}" if ok else "Результат не найден.")

async def send_classify_card(message: Message, after_id: int = 0):
    row, total = await get_unclassified_next(after_id)
    if not row:
        if total:
            await message.answer(f"Дальше по списку пусто. Пропущенных без класса: {total}. Запусти /classify заново.")
        else:
            await message.answer("✅ У всех результатов есть класс.")
        return
    name = f"@{row['username']}" if row["username"] else row["full_name"]
    season = SEASON_LABELS.get(row["season"], row["season"])
    caption = (f"🗂 Без класса осталось: {total}\n🆔 {row['id']} · {row['time_display']} — {row['car']}\n"
               f"👤 {name} · {season}\n\nВыбери класс:")
    rows = [
        [InlineKeyboardButton(text=c, callback_data=f"clsq:{row['id']}:{c}") for c in CLASSES[:4]],
        [InlineKeyboardButton(text=c, callback_data=f"clsq:{row['id']}:{c}") for c in CLASSES[4:]],
        [InlineKeyboardButton(text="⏭ Пропустить", callback_data=f"clsq_skip:{row['id']}")],
    ]
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    if row["proof_file_id"] and row["proof_type"] == "video":
        await message.answer_video(video=row["proof_file_id"], caption=caption, reply_markup=kb)
    elif row["proof_file_id"]:
        await message.answer_photo(photo=row["proof_file_id"], caption=caption, reply_markup=kb)
    else:
        await message.answer(caption + "\n(без доказательства)", reply_markup=kb)

@dp.message(Command("classify"))
async def cmd_classify(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔")
        return
    await send_classify_card(message, 0)

@dp.callback_query(F.data.startswith("clsq:"))
async def classify_pick_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Только админ", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or parts[2] not in CLASSES:
        await callback.answer("?")
        return
    rid = int(parts[1])
    if not await set_result_class(rid, parts[2]):
        await callback.answer("Не найден", show_alert=True)
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer(f"✅ {parts[2]}")
    await send_classify_card(callback.message, rid)

@dp.callback_query(F.data.startswith("clsq_skip:"))
async def classify_skip_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ Только админ", show_alert=True)
        return
    rid = callback.data.split(":")[1]
    if not rid.isdigit():
        await callback.answer("?")
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await callback.answer("Пропущено")
    await send_classify_card(callback.message, int(rid))

HELP_TEXT = (
    "❓ <b>Помощь</b>\n\n"
    "<b>Как добавить результат</b> (кнопка «➕ Добавить результат» или /add):\n"
    "1. Выбери машину из списка или введи новую.\n"
    "2. Выбери <b>класс</b> — как в лидерборде Нюрбургринга (A, B, C, D, S, U, F1). "
    "Класс зависит от мощности двигателя, одна машина может быть в разных классах.\n"
    "3. Введи время: <code>5:23.456</code>.\n"
    "4. Отправь фото или видео. Скриншот делай <b>у лидерборда Нюрбургринга</b> — "
    "там видны класс и время.\n\n"
    "<b>Рейтинги</b>\n"
    "/top — топ заездов, /pilots — лучшие пилоты. Сначала выбери класс; "
    "кнопка «🌐 Все классы вместе» показывает общий зачёт. Там же можно переключить сезон.\n"
    "/stats — статистика по классам\n"
    "/cars — машины и лучшие времена по классам\n"
    "/my — твои результаты (можно посмотреть доказательство или удалить)\n"
    "🏁 Ивент — текущий ивент\n\n"
    "<b>Обозначения</b>\n"
    "[U], [C], [F1]… — класс результата, [–] — класс не указан (старые записи).\n\n"
    "<b>Доступ</b>\n"
    "/pay — статус доступа и оплата. Первые " + str(TRIAL_DAYS) + " дней бесплатно, потом " + str(PRICE_STARS) +
    " ⭐ на " + str(PAID_DAYS) + " дней. Рейтинги и статистика всегда бесплатны. /terms, /paysupport — условия и вопросы по оплате.\n\n"
    "<b>Прочее</b>\n"
    "/menu — главное меню с кнопками разделов\n"
    "/cancel — отменить текущее действие\n"
    "Нет доступа к добавлению? Нажми /start и отправь «📝 Заявка на допуск»."
)
HELP_ADMIN = (
    "\n\n🔧 <b>Для админа</b>\n"
    "/classify — проставить класс старым результатам по очереди\n"
    "/grant ID ДНИ — выдать доступ, /payments — платежи, /refund НОМЕР — вернуть Stars\n"
    "/setclass ID КЛАСС — задать класс вручную (A B C D S U F1 или none)\n"
    "В «📋 Мои результаты → 📎 Доказательство» и в списках заездов у админа под фото есть кнопки классов.\n"
    "/editcar /delcar /delresult /allow /deny /allows /testdaily /testweekly /event_announce"
)

@dp.message(Command("help"))
@dp.message(F.text == "❓ Помощь")
async def cmd_help(message: Message):
    text = HELP_TEXT + (HELP_ADMIN if is_admin(message.from_user.id) else "")
    await message.answer(text, parse_mode="HTML", reply_markup=get_main_keyboard())

@dp.callback_query(F.data.startswith("del_my:"))
async def confirm_delete_my_result(callback: CallbackQuery):
    rid = int(callback.data.split(":")[1])
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да", callback_data=f"confirm_del:{rid}"),
        InlineKeyboardButton(text="❌ Нет", callback_data="show_delete_list"),
    ]])
    await callback.message.edit_text("Точно удалить?", reply_markup=kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("confirm_del:"))
async def delete_my_result(callback: CallbackQuery):
    deleted = await delete_result(int(callback.data.split(":")[1]), user_id=callback.from_user.id)
    if deleted:
        await callback.answer("✅ Удалено")
        rows = await get_user_results(callback.from_user.id)
        if not rows:
            await callback.message.edit_text("Все удалены.")
            return
        buttons = [[InlineKeyboardButton(text=f"🗑 {class_tag(r['car_class'])} {r['time_display']} — {r['car']}"[:60], callback_data=f"del_my:{r['id']}")] for r in rows]
        buttons.append([InlineKeyboardButton(text="« Назад", callback_data="back_to_my")])
        await callback.message.edit_text("Удалить:", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    else:
        await callback.answer("Ошибка", show_alert=True)

async def build_cars_page(page: int):
    rows = [r for r in await get_all_cars(season=SEASON_CURRENT) if r["count"]]
    if not rows:
        return None
    rows.sort(key=lambda r: (-r["count"], r["name_original"].casefold()))
    chunk, page, pages = page_slice(rows, page)
    bests = {}
    for b in await get_car_class_bests(SEASON_CURRENT):
        bests.setdefault(b["id"], []).append(b)
    lines = [header("🏎", "Машины", SEASON_LABELS[SEASON_CURRENT], f"всего {len(rows)}")]
    for row in chunk:
        cb = sorted(bests.get(row["id"], []), key=lambda b: class_sort_key(b["car_class"]))
        best = " · ".join(f"{class_tag(b['car_class'])} <code>{format_time(b['best_ms'])}</code>" for b in cb) or "—"
        lines.append(f"• <b>{row['name_original']}</b> — {row['count']} рез.\n  {best}\n")
    kb_rows = nav_row("carspage", page, pages)
    kb_rows.append([InlineKeyboardButton(text="ℹ️ Подробнее", callback_data="show_cars_list")])
    kb_rows.append(home_row())
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)

@dp.message(Command("cars"))
@dp.message(F.text == "🏎 Машины")
async def cmd_cars(message: Message):
    res = await build_cars_page(0)
    if res is None:
        await message.answer("Пока нет машин в текущем сезоне.")
        return
    await message.answer(res[0], parse_mode="HTML", reply_markup=res[1])

@dp.callback_query(F.data.startswith("carspage:"))
async def cars_page_cb(callback: CallbackQuery):
    res = await build_cars_page(parse_page(callback.data))
    if res is None:
        await callback.answer("Пусто", show_alert=True)
        return
    await show_screen(callback, res[0], res[1])

async def render_cars_select(callback: CallbackQuery, page: int):
    rows = sorted(await get_all_cars(), key=lambda r: r["name_original"].casefold())
    if not rows:
        await callback.answer("Пусто", show_alert=True)
        return
    chunk, page, pages = page_slice(rows, page)
    buttons = [[InlineKeyboardButton(text=f"ℹ️ {r['name_original']}"[:60], callback_data=f"car_info:{r['id']}")] for r in chunk]
    buttons += nav_row("carsel", page, pages)
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data="back_to_cars")])
    buttons.append(home_row())
    await show_screen(callback, "Выбери машину:", InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.callback_query(F.data == "show_cars_list")
async def show_cars_list(callback: CallbackQuery):
    await render_cars_select(callback, 0)

@dp.callback_query(F.data.startswith("carsel:"))
async def cars_select_page(callback: CallbackQuery):
    await render_cars_select(callback, parse_page(callback.data))

@dp.callback_query(F.data == "back_to_cars")
async def back_to_cars(callback: CallbackQuery):
    res = await build_cars_page(0)
    if res is None:
        await show_screen(callback, "Пока нет машин в текущем сезоне.", InlineKeyboardMarkup(inline_keyboard=[home_row()]))
    else:
        await show_screen(callback, res[0], res[1])

@dp.callback_query(F.data.startswith("car_info:"))
async def show_car_info(callback: CallbackQuery):
    car_id = int(callback.data.split(":")[1])
    car = await get_car_details(car_id, season=SEASON_CURRENT)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    cb = sorted([b for b in await get_car_class_bests(SEASON_CURRENT) if b["id"] == car_id],
                key=lambda b: class_sort_key(b["car_class"]))
    best_lines = "".join(f"{class_tag(b['car_class'])} <b>{format_time(b['best_ms'])}</b> ({b['cnt']} рез.)\n" for b in cb) or "—\n"
    text = (f"🏎 <b>{car['name_original']}</b>\n<i>{SEASON_LABELS[SEASON_CURRENT]}</i>\n\n"
            f"📊 Результатов: {car['results_count']}\n⏱ Лучшее по классам:\n{best_lines}\n")
    if car["power_hp"]:
        text += f"⚡ {car['power_hp']} л.с.\n"
    if car["torque_nm"]:
        text += f"🔧 {car['torque_nm']} Н·м\n"
    if car.get("transmission"):
        text += f"⚙️ КПП: {car['transmission']}\n"
    if car["drivetrain"]:
        text += f"🔄 Привод: {car['drivetrain']}\n"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏁 Заезды (текущий сезон)", callback_data=f"car_results:{car_id}:{SEASON_CURRENT}")],
        [InlineKeyboardButton(text="📂 Заезды (до обновления)", callback_data=f"car_results:{car_id}:{SEASON_LEGACY}")],
        [InlineKeyboardButton(text="« Назад", callback_data="show_cars_list")],
        home_row(),
    ])
    if car["photo_file_id"]:
        await callback.message.answer_photo(photo=car["photo_file_id"], caption=text, parse_mode="HTML", reply_markup=kb)
        await callback.answer()
    else:
        await show_screen(callback, text, kb)

@dp.callback_query(F.data.startswith("car_results:"))
async def show_car_results(callback: CallbackQuery):
    parts = callback.data.split(":")
    car_id = int(parts[1])
    season = parts[2] if len(parts) > 2 else SEASON_CURRENT
    car = await get_car_details(car_id, season=season)
    rows = await get_car_results(car_id, season=season)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    label = SEASON_LABELS.get(season, season)
    if not rows:
        await callback.answer(f"Нет заездов ({label})", show_alert=True)
        return
    lines = [f"🏁 <b>{car['name_original']}</b>\n<i>{label}</i>\n"]
    rows = sorted(rows, key=lambda r: (class_sort_key(r["car_class"]), r["time_ms"]))
    counters = {}
    for r in rows:
        name = f"@{r['username']}" if r["username"] else r["full_name"]
        mark = " 📎" if r.get("proof_file_id") else ""
        counters[r["car_class"]] = counters.get(r["car_class"], 0) + 1
        lines.append(f"{counters[r['car_class']]}. {class_tag(r['car_class'])} <b>{r['time_display']}</b> — {name}{mark}")
    text = "\n".join(lines)
    if len(text) > 3500:
        text = "\n".join(lines[:40]) + f"\n… ещё {len(rows)-40}"
    buttons = []
    for r in rows:
        if r.get("proof_file_id"):
            name = f"@{r['username']}" if r["username"] else (r["full_name"] or "")
            buttons.append([InlineKeyboardButton(text=f"📎 {class_tag(r['car_class'])} {r['time_display']} — {name}"[:60], callback_data=f"view_proof:{r['id']}")])
    buttons.append([InlineKeyboardButton(text="« Назад", callback_data=f"car_info:{car_id}")])
    buttons.append(home_row())
    await show_screen(callback, text, InlineKeyboardMarkup(inline_keyboard=buttons))

async def rename_car(car_id: int, new_name: str):
    norm = normalize_car_name(new_name)
    async with pool.acquire() as conn:
        cur = await conn.fetchrow("SELECT id FROM cars WHERE id=$1", car_id)
        if not cur:
            return "missing", None
        other = await conn.fetchrow("SELECT id, name_original FROM cars WHERE name_normalized=$1 AND id<>$2", norm, car_id)
        if other:
            return "exists", other
        await conn.execute("UPDATE cars SET name_original=$1, name_normalized=$2 WHERE id=$3", new_name.strip(), norm, car_id)
    return "ok", None

async def merge_cars(from_id: int, to_id: int):
    if from_id == to_id:
        return None
    async with pool.acquire() as conn:
        async with conn.transaction():
            a = await conn.fetchrow("SELECT id FROM cars WHERE id=$1", from_id)
            b = await conn.fetchrow("SELECT id FROM cars WHERE id=$1", to_id)
            if not a or not b:
                return None
            res = await conn.execute("UPDATE results SET car_id=$1 WHERE car_id=$2", to_id, from_id)
            await conn.execute("DELETE FROM cars WHERE id=$1", from_id)
            return int(res.split()[-1])

async def render_car_picker(target, page: int, nav_prefix: str, item_prefix: str, title: str, icon: str = ""):
    rows = sorted(await get_all_cars(), key=lambda r: r["name_original"].casefold())
    if not rows:
        await show_screen(target, "Машин нет.", None)
        return
    chunk, page, pages = page_slice(rows, page)
    buttons = [[InlineKeyboardButton(text=f"{icon}{r['name_original']}"[:60], callback_data=f"{item_prefix}:{r['id']}")] for r in chunk]
    buttons += nav_row(nav_prefix, page, pages)
    await show_screen(target, title, InlineKeyboardMarkup(inline_keyboard=buttons))

@dp.message(Command("editcar"))
async def cmd_editcar(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("⛔")
        return
    await state.set_state(EditCar.choosing_car)
    await render_car_picker(message, 0, "editcarpage", "editcar_select", "Выбери машину для редактирования:")

@dp.callback_query(F.data.startswith("editcarpage:"))
async def editcar_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    await render_car_picker(callback, parse_page(callback.data), "editcarpage", "editcar_select", "Выбери машину для редактирования:")

@dp.callback_query(F.data.startswith("editcar_select:"))
async def editcar_selected(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    car_id = int(callback.data.split(":")[1])
    car = await get_car_details(car_id)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    await state.update_data(edit_car_id=car_id)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Изменить название", callback_data=f"editcar_name:{car_id}")],
        [InlineKeyboardButton(text="⚙️ Фото и параметры", callback_data=f"editcar_params:{car_id}")],
        [InlineKeyboardButton(text="« Назад", callback_data="editcarpage:0")],
    ])
    await callback.message.edit_text(f"🏎 <b>{car['name_original']}</b>\nЧто изменить?", parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("editcar_params:"))
async def editcar_params(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    await state.update_data(edit_car_id=int(callback.data.split(":")[1]))
    await state.set_state(EditCar.waiting_photo)
    await callback.message.edit_text("Пришли фото машины или <code>-</code> (пропустить).\n/cancel — отмена.", parse_mode="HTML")
    await callback.answer()

@dp.callback_query(F.data.startswith("editcar_name:"))
async def editcar_name_start(callback: CallbackQuery, state: FSMContext):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    car_id = int(callback.data.split(":")[1])
    car = await get_car_details(car_id)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    await state.update_data(edit_car_id=car_id)
    await state.set_state(EditCar.waiting_name)
    await callback.message.edit_text(
        f"Текущее название: <b>{car['name_original']}</b>\nНапиши новое название.\n/cancel — отмена.", parse_mode="HTML")
    await callback.answer()

@dp.message(EditCar.waiting_name)
async def editcar_name_input(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if len(raw) < 2 or len(raw) > 80 or not normalize_car_name(raw):
        await message.answer("Название от 2 до 80 символов.\n/cancel — отмена.")
        return
    data = await state.get_data()
    car_id = data["edit_car_id"]
    old = await get_car_details(car_id)
    status, other = await rename_car(car_id, raw)
    if status == "ok":
        await state.clear()
        await message.answer(f"✅ Название изменено:\n{old['name_original']} → <b>{raw}</b>", parse_mode="HTML",
                             reply_markup=get_main_keyboard())
    elif status == "exists":
        await state.clear()
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Объединить", callback_data=f"editcar_merge:{car_id}:{other['id']}")],
            [InlineKeyboardButton(text="❌ Нет", callback_data="close_menu")],
        ])
        await message.answer(
            f"Машина <b>{other['name_original']}</b> уже есть.\nОбъединить? Все результаты «{old['name_original']}» "
            f"перейдут в «{other['name_original']}», а «{old['name_original']}» будет удалена.",
            parse_mode="HTML", reply_markup=kb)
    else:
        await state.clear()
        await message.answer("Машина не найдена.")

@dp.callback_query(F.data.startswith("editcar_merge:"))
async def editcar_merge_cb(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
        await callback.answer("?")
        return
    moved = await merge_cars(int(parts[1]), int(parts[2]))
    if moved is None:
        await callback.message.edit_text("Не получилось объединить (машина не найдена).")
    else:
        await callback.message.edit_text(f"✅ Объединено. Перенесено результатов: {moved}")
    await callback.answer()

@dp.message(EditCar.waiting_photo, F.photo)
async def editcar_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    await update_car_info(data["edit_car_id"], photo_file_id=message.photo[-1].file_id)
    await state.set_state(EditCar.waiting_power)
    await message.answer("Мощность л.с. или -")

@dp.message(EditCar.waiting_photo)
async def editcar_photo_skip(message: Message, state: FSMContext):
    if message.text and message.text.strip() == "-":
        await state.set_state(EditCar.waiting_power)
        await message.answer("Мощность л.с. или -")
    else:
        await message.answer("Фото или -")

@dp.message(EditCar.waiting_power)
async def editcar_power(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()
    if text != "-" and text.isdigit():
        await update_car_info(data["edit_car_id"], power_hp=int(text))
    elif text != "-":
        await message.answer("Число или -")
        return
    await state.set_state(EditCar.waiting_torque)
    await message.answer("Момент Н·м или -")

@dp.message(EditCar.waiting_torque)
async def editcar_torque(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    data = await state.get_data()
    if text != "-" and text.isdigit():
        await update_car_info(data["edit_car_id"], torque_nm=int(text))
    elif text != "-":
        await message.answer("Число или -")
        return
    await state.set_state(EditCar.waiting_transmission)
    await message.answer("КПП: MT/AT/DCT/SEQ/CVT или -")

@dp.message(EditCar.waiting_transmission)
async def editcar_transmission(message: Message, state: FSMContext):
    raw = (message.text or "").strip()
    data = await state.get_data()
    mapping = {"MT": "MT", "AT": "AT", "DCT": "DCT", "SEQ": "SEQ", "CVT": "CVT", "ВАРИАТОР": "CVT"}
    key = raw.upper() if raw != "-" else "-"
    if key != "-" and key in mapping:
        await update_car_info(data["edit_car_id"], transmission=mapping[key])
    elif key != "-":
        await message.answer("MT/AT/DCT/SEQ/CVT или -")
        return
    await state.set_state(EditCar.waiting_drivetrain)
    await message.answer("Привод: FWD/RWD/AWD/4WD или -")

@dp.message(EditCar.waiting_drivetrain)
async def editcar_drivetrain(message: Message, state: FSMContext):
    text = (message.text or "").strip().upper()
    data = await state.get_data()
    if text != "-" and text in ("FWD", "RWD", "AWD", "4WD"):
        await update_car_info(data["edit_car_id"], drivetrain=text)
    elif text != "-":
        await message.answer("FWD/RWD/AWD/4WD или -")
        return
    await state.clear()
    car = await get_car_details(data["edit_car_id"])
    await message.answer(f"✅ <b>{car['name_original']}</b> обновлена.", parse_mode="HTML", reply_markup=get_main_keyboard())

@dp.message(Command("delresult"))
async def cmd_delresult(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔")
        return
    args = message.text.split(maxsplit=1)
    if len(args) < 2 or not args[1].strip().isdigit():
        await message.answer("/delresult ID")
        return
    rid = int(args[1].strip())
    await message.answer("✅" if await delete_result(rid) else "❌")

@dp.message(Command("delcar"))
async def cmd_delcar(message: Message):
    if not is_admin(message.from_user.id):
        await message.answer("⛔")
        return
    await render_car_picker(message, 0, "delcarpage", "admin_delcar", "Какую машину удалить?", icon="🗑 ")

@dp.callback_query(F.data.startswith("delcarpage:"))
async def delcar_page(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    await render_car_picker(callback, parse_page(callback.data), "delcarpage", "admin_delcar", "Какую машину удалить?", icon="🗑 ")

@dp.callback_query(F.data.startswith("admin_delcar:"))
async def admin_delete_car_confirm(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    car_id = int(callback.data.split(":")[1])
    car = await get_car_details(car_id)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Да, удалить", callback_data=f"admin_delcar_yes:{car_id}"),
        InlineKeyboardButton(text="❌ Нет", callback_data="delcarpage:0"),
    ]])
    await callback.message.edit_text(
        f"Удалить <b>{car['name_original']}</b> вместе со всеми результатами ({car['results_count']} в текущем сезоне и старые)?",
        parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@dp.callback_query(F.data.startswith("admin_delcar_yes:"))
async def admin_delete_car(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    n = await delete_car(int(callback.data.split(":")[1]))
    await callback.message.edit_text(f"✅ Удалено. Результатов: {n}")
    await callback.answer()

async def health_handler(request):
    return web.Response(text="ok")

async def start_health_server():
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = int(os.getenv("PORT", os.getenv("WEB_PORT", 8080)))
    await web.TCPSite(runner, "0.0.0.0", port).start()
    logger.info("Health на %s", port)

async def main():
    await init_db()
    bot = Bot(token=TOKEN)
    try:
        await bot.delete_webhook(drop_pending_updates=True)
    except Exception as e:
        logger.warning("Webhook: %s", e)
    await start_health_server()
    while True:
        try:
            me = await bot.get_me()
            logger.info("@%s", me.username)
            break
        except TelegramUnauthorizedError:
            await asyncio.sleep(60)
        except TelegramRetryAfter as e:
            await asyncio.sleep(min(e.retry_after + 5, 60))
        except Exception as e:
            logger.error("%s", e)
            await asyncio.sleep(15)
    asyncio.create_task(daily_broadcast_loop(bot))
    asyncio.create_task(event_start_announce_loop(bot))
    asyncio.create_task(weekly_broadcast_loop(bot))
    await dp.start_polling(bot)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
