"""Load PB/weekly bootstrap, chart, and fix whitelist apply on /start."""
import ast, runpy, sys, tempfile, urllib.request

BASE_BOOT = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "0ebeb9cf9f4b20ae8eb8664dbb7c270eba473234/main.py"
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
    text = "📈 <b>%s</b>\n<i>%s</i>\n\n%s\n\nПо порядку добавления (до 15)" % (
        car["name_original"], label, chart)
    await callback.message.answer(text, parse_mode="HTML", reply_markup=kb)
    await callback.answer()

@dp.callback_query(F.data == "close_menu")
async def close_menu_chart(callback: CallbackQuery):
    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer()
"""

def inject_chart(src: str) -> str:
    if "build_ascii_time_chart" not in src:
        marker = "async def add_result(user_id, car_id, time_ms, time_display"
        if marker in src:
            src = src.replace(marker, CHART + "\n" + marker, 1)
        else:
            src = src + "\n" + CHART
    if "Динамика" not in src:
        needle = (
            '[InlineKeyboardButton(text="📂 Заезды (до обновления)", '
            'callback_data=f"car_results:{car_id}:{SEASON_LEGACY}")],'
        )
        insert = (
            '[InlineKeyboardButton(text="📂 Заезды (до обновления)", '
            'callback_data=f"car_results:{car_id}:{SEASON_LEGACY}")],\n'
            '        [InlineKeyboardButton(text="📈 Динамика", '
            'callback_data=f"car_chart:{car_id}:{SEASON_CURRENT}")],'
        )
        if needle in src:
            src = src.replace(needle, insert, 1)
    return src


def inject_start_apply(src: str) -> str:
    """Ensure /start shows apply button for non-whitelisted users."""
    if "async def cmd_start" in src:
        start_chunk = src.split("async def cmd_start")[1].split("async def ")[0]
        if "apply_whitelist" in start_chunk:
            return src

    candidates = [
        (
            "    if is_admin(message.from_user.id):\n"
            "        text += \"\\n\\n🔧 Админ: /editcar /delcar /delresult /testdaily /allow /deny /allows\"\n"
            "    await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())"
        ),
        (
            "    if is_admin(message.from_user.id):\n"
            "        text += \"\\n\\n🔧 Админ: /editcar /delcar /delresult /testdaily /testweekly /allow /deny /allows\"\n"
            "    await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())"
        ),
    ]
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
    for old in candidates:
        if old in src:
            return src.replace(old, replacement, 1)
    return src


def main():
    print("Loading bootstrap + chart + start apply…", flush=True)
    boot = urllib.request.urlopen(BASE_BOOT, timeout=60).read().decode("utf-8")
    ns = {}
    code = boot.replace('if __name__ == "__main__":\n    main()\n', "")
    exec(compile(code, "boot.py", "exec"), ns)
    base_url = ns.get("BASE") or (
        "https://raw.githubusercontent.com/ed086818/race-bot/"
        "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
    )
    data = urllib.request.urlopen(base_url, timeout=60).read().decode("utf-8")
    if "patch" in ns:
        data = ns["patch"](data)
    elif "apply_patches" in ns:
        data = ns["apply_patches"](data)
    data = inject_chart(data)
    data = inject_start_apply(data)
    if 'callback_data="apply_whitelist"' not in data:
        print("WARNING: apply button not injected", flush=True)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")


if __name__ == "__main__":
    main()
