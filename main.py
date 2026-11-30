"""Load known-good bot and inject weekly digest + extras."""
import ast
import runpy
import sys
import tempfile
from pathlib import Path

import urllib.request

BASE_URL = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
)

# --- patch applied to base source before exec ---
PATCH_HELPERS = r'''
async def get_user_best_ms(user_id, season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT MIN(time_ms) as best FROM results WHERE user_id=$1 AND track=$2 AND season=$3",
            user_id, TRACK, season,
        )
        return row["best"] if row else None

async def get_car_best(car_id, season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            """SELECT r.time_ms, r.time_display, u.username, u.full_name, u.telegram_id
               FROM results r JOIN users u ON u.telegram_id=r.user_id
               WHERE r.car_id=$1 AND r.track=$2 AND r.season=$3
               ORDER BY r.time_ms ASC LIMIT 1""",
            car_id, TRACK, season,
        )

async def find_user_by_username(username: str):
    username = username.lstrip("@").lower()
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT telegram_id, username, full_name FROM users WHERE lower(username)=$1",
            username,
        )

async def get_common_cars_best(user_a, user_b, season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT c.id, c.name_original,
                      MIN(r_a.time_ms) as a_ms, MIN(r_b.time_ms) as b_ms
               FROM cars c
               JOIN results r_a ON r_a.car_id=c.id AND r_a.user_id=$1 AND r_a.track=$3 AND r_a.season=$4
               JOIN results r_b ON r_b.car_id=c.id AND r_b.user_id=$2 AND r_b.track=$3 AND r_b.season=$4
               GROUP BY c.id, c.name_original
               ORDER BY LEAST(MIN(r_a.time_ms), MIN(r_b.time_ms)) ASC""",
            user_a, user_b, TRACK, season,
        )

async def get_weekly_pilot_bests(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            """SELECT DISTINCT ON (r.user_id) r.user_id, r.time_ms, r.time_display,
                      c.name_original as car, u.username, u.full_name
               FROM results r
               JOIN cars c ON c.id=r.car_id
               JOIN users u ON u.telegram_id=r.user_id
               WHERE r.track=$1 AND r.season=$2
                 AND r.created_at >= NOW() - INTERVAL '7 days'
               ORDER BY r.user_id, r.time_ms ASC""",
            TRACK, season,
        )

async def get_weekly_biggest_progress(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT u.telegram_id, u.username, u.full_name,
                      MIN(r.time_ms) FILTER (WHERE r.created_at >= NOW() - INTERVAL '7 days') as week_best,
                      MIN(r.time_ms) FILTER (WHERE r.created_at < NOW() - INTERVAL '7 days') as prev_best
               FROM results r
               JOIN users u ON u.telegram_id = r.user_id
               WHERE r.track=$1 AND r.season=$2
               GROUP BY u.telegram_id, u.username, u.full_name
               HAVING MIN(r.time_ms) FILTER (WHERE r.created_at >= NOW() - INTERVAL '7 days') IS NOT NULL
                  AND MIN(r.time_ms) FILTER (WHERE r.created_at < NOW() - INTERVAL '7 days') IS NOT NULL""",
            TRACK, season,
        )
    best, best_delta = None, 0
    for r in rows:
        delta = r["prev_best"] - r["week_best"]
        if delta > best_delta:
            best_delta = delta
            best = r
    return best, best_delta

async def build_weekly_message() -> str:
    rows = await get_weekly_pilot_bests(SEASON_CURRENT)
    rows = sorted(rows, key=lambda r: r["time_ms"])[:3]
    progress, delta = await get_weekly_biggest_progress(SEASON_CURRENT)
    lines = [f"📅 <b>Итоги недели — {TRACK}</b>", f"<i>{SEASON_LABELS[SEASON_CURRENT]}</i>\n"]
    if not rows:
        lines.append("За неделю результатов пока нет.")
    else:
        medals = ["🥇", "🥈", "🥉"]
        lines.append("<b>Топ-3 лучших круга недели</b> (личный лучший):")
        for i, r in enumerate(rows):
            name = f"@{r['username']}" if r["username"] else r["full_name"]
            lines.append(f"{medals[i]} <b>{r['time_display']}</b> — {r['car']}\n👤 {name}")
    if progress and delta > 0:
        name = f"@{progress['username']}" if progress["username"] else progress["full_name"]
        lines.append(
            f"\n📈 <b>Прогресс недели:</b> {name}\n"
            f"{format_time(progress['prev_best'])} → {format_time(progress['week_best'])} "
            f"(<b>{format_delta(-delta)}</b>)"
        )
    lines.append("\nПиши круги в @Racer_cpm2_bot")
    return "\n".join(lines)

async def send_weekly_digest(bot: Bot):
    text = await build_weekly_message()
    try:
        await bot.send_message(
            chat_id=DAILY_CHAT_ID, text=text, parse_mode="HTML",
            message_thread_id=DAILY_THREAD_ID,
        )
        logger.info("Недельная рассылка отправлена")
    except Exception as e:
        logger.error("Ошибка недельной рассылки: %s", e)

async def weekly_broadcast_loop(bot: Bot):
    while True:
        now = datetime.now(DAILY_TZ)
        days_ahead = (WEEKLY_WEEKDAY - now.weekday()) % 7
        target = now.replace(hour=WEEKLY_HOUR, minute=WEEKLY_MINUTE, second=0, microsecond=0)
        target += timedelta(days=days_ahead)
        if target <= now:
            target += timedelta(days=7)
        wait_sec = (target - now).total_seconds()
        logger.info("Следующая недельная рассылка через %.0f сек (%s)", wait_sec, target.isoformat())
        await asyncio.sleep(wait_sec)
        await send_weekly_digest(bot)
        await asyncio.sleep(60)
'''


def apply_patches(src: str) -> str:
    # weekly constants
    if "WEEKLY_HOUR" not in src:
        src = src.replace(
            "DAILY_MINUTE = 0\n",
            "DAILY_MINUTE = 0\nWEEKLY_WEEKDAY = 0\nWEEKLY_HOUR = 13\nWEEKLY_MINUTE = 0\n",
            1,
        )
    # inject helpers before add_result
    marker = "async def add_result(user_id, car_id, time_ms, time_display"
    if "async def weekly_broadcast_loop" not in src and marker in src:
        src = src.replace(marker, PATCH_HELPERS + "\n" + marker, 1)
    # start weekly task
    if "weekly_broadcast_loop(bot)" not in src:
        src = src.replace(
            "asyncio.create_task(daily_broadcast_loop(bot))",
            "asyncio.create_task(daily_broadcast_loop(bot))\n    asyncio.create_task(weekly_broadcast_loop(bot))",
            1,
        )
    # admin test command
    if "testweekly" not in src:
        src = src.replace(
            'await message.answer("✅ Тест отправлен.")',
            'await message.answer("✅ Дневной тест отправлен.")\n\n'
            '@dp.message(Command("testweekly"))\n'
            'async def cmd_testweekly(message: Message, bot: Bot):\n'
            '    if not is_admin(message.from_user.id):\n'
            '        await message.answer("⛔ Только для админов.")\n'
            '        return\n'
            '    await send_weekly_digest(bot)\n'
            '    await message.answer("✅ Недельный тест отправлен.")',
            1,
        )
    return src


def main():
    print("Loading base main.py and applying weekly patch…", flush=True)
    data = urllib.request.urlopen(BASE_URL, timeout=60).read().decode("utf-8")
    data = apply_patches(data)
    # syntax check
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")


if __name__ == "__main__":
    main()
