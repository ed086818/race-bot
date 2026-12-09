"""Bootstrap: pure bot + chart + apply + Civic EK9 event."""
import ast, runpy, sys, tempfile, urllib.request

PURE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
)
EVENT = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "c14475ab93361bca845f5782404b9a1c351b690f/event_inject.py"
)
ANNOUNCE_PATCH = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "main/event_announce_patch.py"
)

CHART = r"""
async def get_car_results_chrono(car_id, season=None, limit=15):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT r.id, r.time_ms, r.time_display, r.created_at, u.username, u.full_name "
            "FROM results r JOIN users u ON u.telegram_id=r.user_id "
            "WHERE r.car_id=$1 AND r.track=$2 AND r.season=$3 ORDER BY r.created_at ASC LIMIT $4",
            car_id, TRACK, season, limit)

def build_ascii_time_chart(rows, max_bar=12) -> str:
    if not rows:
        return "Нет данных для графика."
    times = [r["time_ms"] for r in rows]
    t_min, t_max = min(times), max(times)
    span = max(t_max - t_min, 1)
    lines = []
    for r in rows:
        if r["time_ms"] == t_min:
            bar = "★"
        else:
            width = max(1, int(round((r["time_ms"] - t_min) / span * max_bar)))
            bar = "█" * width
        name = ("@" + r["username"]) if r["username"] else (r["full_name"] or "")
        lines.append("%s %s  %s" % (r["time_display"], bar, name))
    return "<pre>%s</pre>\n<i>★ лучший · длиннее = медленнее</i>" % ("\n".join(lines))

@dp.callback_query(F.data.startswith("car_chart:"))
async def show_car_chart(callback: CallbackQuery):
    parts = callback.data.split(":")
    car_id = int(parts[1])
    season = parts[2] if len(parts) > 2 else SEASON_CURRENT
    car = await get_car_details(car_id, season=season)
    rows = await get_car_results_chrono(car_id, season=season, limit=15)
    if not car:
        await callback.answer("Не найдена", show_alert=True)
        return
    label = SEASON_LABELS.get(season, season)
    if not rows:
        await callback.answer("Нет заездов", show_alert=True)
        return
    chart = build_ascii_time_chart(rows)
    other = SEASON_LEGACY if season == SEASON_CURRENT else SEASON_CURRENT
    other_label = "📂 До обновления" if other == SEASON_LEGACY else "🆕 Текущий сезон"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=other_label, callback_data="car_chart:%s:%s" % (car_id, other))],
        [InlineKeyboardButton(text="« Закрыть", callback_data="close_menu")],
    ])
    text = "📈 <b>%s</b>\n<i>%s</i>\n\n%s" % (car["name"], label, chart)
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()
"""

def inject_start_apply(src: str) -> str:
    """Ensure /start shows apply button for non-whitelisted users."""
    if "async def cmd_start" in src:
        start_chunk = src.split("async def cmd_start")[1].split("async def ")[0]
        if "apply_whitelist" in start_chunk:
            return src
    c1 = (
        "    if is_admin(message.from_user.id):\n"
        "        text += \"\\n\\n🔧 Админ: /editcar /delcar /delresult /testdaily /allow /deny /allows\"\n"
        "    await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())"
    )
    c2 = (
        "    if is_admin(message.from_user.id):\n"
        "        text += \"\\n\\n🔧 Админ: /editcar /delcar /delresult /testdaily /testweekly /allow /deny /allows\"\n"
        "    await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())"
    )
    replacement = (
        "    if is_admin(message.from_user.id):\n"
        "        text += \"\\n\\n🔧 Админ: /editcar /delcar /delresult /testdaily /testweekly /allow /deny /allows\"\n"
        "    if not await is_whitelisted(message.from_user.id):\n"
        "        await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())\n"
        "        kb = InlineKeyboardMarkup(inline_keyboard=[\n"
        "            [InlineKeyboardButton(text=\"📝 Заявка на допуск\", callback_data=\"apply_whitelist\")],\n"
        "        ])\n"
        "        await message.answer(\n"
        "            \"Чтобы добавлять результаты, отправь заявку админу:\",\n"
        "            reply_markup=kb,\n"
        "        )\n"
        "    else:\n"
        "        await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())"
    )
    for old in (c1, c2):
        if old in src:
            return src.replace(old, replacement, 1)
    return src

def inject_chart(src: str) -> str:
    if "build_ascii_time_chart" in src:
        return src
    marker = "async def add_result(user_id, car_id, time_ms, time_display"
    if marker not in src:
        raise SystemExit("add_result marker missing in pure source")
    return src.replace(marker, CHART + "\n" + marker, 1)

def inject_event(src: str, event_code: str) -> str:
    if "ensure_event_tables" in src:
        return src
    marker = "async def add_result(user_id, car_id, time_ms, time_display"
    if marker not in src:
        raise SystemExit("add_result marker missing for event")
    src = src.replace(marker, event_code + "\n" + marker, 1)
    old_kb = '[KeyboardButton(text="📋 Мои результаты"), KeyboardButton(text="📊 Статистика")],'
    new_kb = (
        '[KeyboardButton(text="📋 Мои результаты"), KeyboardButton(text="📊 Статистика")],\n'
        '            [KeyboardButton(text="🏁 Ивент")],'
    )
    if old_kb in src and 'KeyboardButton(text="🏁 Ивент")' not in src:
        src = src.replace(old_kb, new_kb, 1)
    needle = 'logger.info("PostgreSQL база инициализирована")'
    if needle in src and "await ensure_event_tables()" not in src:
        src = src.replace(needle, needle + "\n    await ensure_event_tables()", 1)
    src = src.replace("/allow /deny /allows", "/allow /deny /allows /event_announce", 1)
    task_old = "asyncio.create_task(daily_broadcast_loop(bot))"
    task_new = (
        "asyncio.create_task(daily_broadcast_loop(bot))\n"
        "    asyncio.create_task(event_start_announce_loop(bot))"
    )
    if task_old in src and "create_task(event_start_announce_loop" not in src:
        src = src.replace(task_old, task_new, 1)
    return src

def main():
    print("Loading pure source…", flush=True)
    data = urllib.request.urlopen(PURE, timeout=60).read().decode("utf-8")
    print("Inject chart…", flush=True)
    data = inject_chart(data)
    print("Inject start apply…", flush=True)
    data = inject_start_apply(data)
    print("Loading event inject…", flush=True)
    event_code = urllib.request.urlopen(EVENT, timeout=60).read().decode("utf-8")
    # drop old /event_announce from base inject (patch provides the real one)
    _marker = '@dp.message(Command("event_announce"))'
    if _marker in event_code:
        event_code = event_code[:event_code.rfind(_marker)].rstrip() + "\n"
    try:
        event_code += "\n" + urllib.request.urlopen(ANNOUNCE_PATCH, timeout=30).read().decode("utf-8")
    except Exception as _e:
        print("announce patch skip:", _e, flush=True)
    data = inject_event(data, event_code)
    if "ensure_event_tables" not in data:
        print("WARNING: event not injected", flush=True)
    if "🏁 Ивент" not in data:
        print("WARNING: event button missing", flush=True)
    if "apply_whitelist" not in data:
        print("WARNING: apply button missing", flush=True)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    print("OK", len(data), flush=True)
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
