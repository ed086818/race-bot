"""Base bot + weekly + PB + apply (compact)."""
importimport ast, runpy, sys, tempfile, urllib.request

BASE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
)

EXTRA = r'''
async def get_user_best_ms(user_id, season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT MIN(time_ms) as best FROM results WHERE user_id=$1 AND track=$2 AND season=$3",
            user_id, TRACK, season)
        return row["best"] if row else None

async def get_car_best(car_id, season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetchrow(
            "SELECT r.time_ms, r.time_display, u.username, u.full_name, u.telegram_id "
            "FROM results r JOIN users u ON u.telegram_id=r.user_id "
            "WHERE r.car_id=$1 AND r.track=$2 AND r.season=$3 ORDER BY r.time_ms ASC LIMIT 1",
            car_id, TRACK, season)

async def get_weekly_pilot_bests(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        return await conn.fetch(
            "SELECT DISTINCT ON (r.user_id) r.user_id, r.time_ms, r.time_display, "
            "c.name_original as car, u.username, u.full_name FROM results r "
            "JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id "
            "WHERE r.track=$1 AND r.season=$2 AND r.created_at >= NOW() - INTERVAL '7 days' "
            "ORDER BY r.user_id, r.time_ms ASC", TRACK, season)

async def get_weekly_biggest_progress(season=None):
    if season is None:
        season = SEASON_CURRENT
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT u.telegram_id, u.username, u.full_name, "
            "MIN(r.time_ms) FILTER (WHERE r.created_at >= NOW() - INTERVAL '7 days') as week_best, "
            "MIN(r.time_ms) FILTER (WHERE r.created_at < NOW() - INTERVAL '7 days') as prev_best "
            "FROM results r JOIN users u ON u.telegram_id=r.user_id WHERE r.track=$1 AND r.season=$2 "
            "GROUP BY u.telegram_id, u.username, u.full_name "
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
    rows = sorted(await get_weekly_pilot_bests(SEASON_CURRENT), key=lambda r: r["time_ms"])[:3]
    progress, delta = await get_weekly_biggest_progress(SEASON_CURRENT)
    lines = ["\U0001F4C5 <b>\u0418\u0442\u043e\u0433\u0438 \u043d\u0435\u0434\u0435\u043b\u0438 \u2014 " + TRACK + "</b>", "<i>" + SEASON_LABELS[SEASON_CURRENT] + "</i>\n"]
    if not rows:
        lines.append("\u0417\u0430 \u043d\u0435\u0434\u0435\u043b\u044e \u0440\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442\u043e\u0432 \u043f\u043e\u043a\u0430 \u043d\u0435\u0442.")
    else:
        lines.append("<b>\u0422\u043e\u043f-3 \u043b\u0443\u0447\u0448\u0438\u0445 \u043a\u0440\u0443\u0433\u0430 \u043d\u0435\u0434\u0435\u043b\u0438</b>:")
        for i, r in enumerate(rows, 1):
            name = ("@" + r["username"]) if r["username"] else r["full_name"]
            lines.append("%s. <b>%s</b> \u2014 %s\n%s" % (i, r["time_display"], r["car"], name))
    if progress and delta > 0:
        name = ("@" + progress["username"]) if progress["username"] else progress["full_name"]
        lines.append("\n<b>\u041f\u0440\u043e\u0433\u0440\u0435\u0441\u0441 \u043d\u0435\u0434\u0435\u043b\u0438:</b> %s\n%s \u2192 %s (<b>%s</b>)" % (
            name, format_time(progress["prev_best"]), format_time(progress["week_best"]), format_delta(-delta)))
    lines.append("\n\u041f\u0438\u0448\u0438 \u043a\u0440\u0443\u0433\u0438 \u0432 @Racer_cpm2_bot")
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
    prev_pb = await get_user_best_ms(user_id, SEASON_CURRENT)
    prev_car = await get_car_best(data["car_id"], SEASON_CURRENT)
    await add_result(user_id, data["car_id"], data["time_ms"], data["time_display"], proof_file_id, proof_type)
    await state.clear()
    facts = await build_result_facts(data["time_ms"])
    extra = []
    if prev_pb is None:
        extra.append("\u041f\u0435\u0440\u0432\u044b\u0439 \u0440\u0435\u0437\u0443\u043b\u044c\u0442\u0430\u0442 \u0432 \u0441\u0435\u0437\u043e\u043d\u0435!")
    elif data["time_ms"] < prev_pb:
        extra.append("<b>\u041b\u0438\u0447\u043d\u044b\u0439 \u0440\u0435\u043a\u043e\u0440\u0434!</b> %s" % format_delta(data["time_ms"] - prev_pb))
    is_car = prev_car is None or data["time_ms"] < prev_car["time_ms"]
    if is_car:
        extra.append("<b>\u0420\u0435\u043a\u043e\u0440\u0434 \u043c\u0430\u0448\u0438\u043d\u044b</b> %s" % data["car_name"])
    extra_txt = ("\n" + "\n".join(extra)) if extra else ""
    await message.answer(
        "\u2705 \u0421\u043e\u0445\u0440\u0430\u043d\u0435\u043d\u043e!\n\U0001F3CE <b>%s</b>\n\u23F1 %s\n\U0001F4C2 %s\n\U0001F4CE %s%s%s" % (
            data["car_name"], data["time_display"], SEASON_LABELS[SEASON_CURRENT], proof_type, extra_txt, facts),
        parse_mode="HTML", reply_markup=get_main_keyboard())
    if is_car:
        name = ("@" + message.from_user.username) if message.from_user.username else message.from_user.full_name
        prev_txt = (" (\u0431\u044b\u043b\u043e %s)" % prev_car["time_display"]) if prev_car else ""
        try:
            await bot.send_message(DAILY_CHAT_ID,
                "\U0001F3C6 <b>\u041d\u043e\u0432\u044b\u0439 \u0440\u0435\u043a\u043e\u0440\u0434 \u043c\u0430\u0448\u0438\u043d\u044b!</b>\n\U0001F3CE %s\n\u23F1 <b>%s</b>%s\n\U0001F464 %s" % (
                    data["car_name"], data["time_display"], prev_txt, name),
                parse_mode="HTML", message_thread_id=DAILY_THREAD_ID)
        except Exception as e:
            logger.error("grp: %s", e)
        if prev_car and prev_car["telegram_id"] != user_id:
            try:
                await bot.send_message(prev_car["telegram_id"],
                    "\u26A1 \u0422\u0432\u043e\u0439 \u0440\u0435\u043a\u043e\u0440\u0434 \u043d\u0430 <b>%s</b> \u043f\u043e\u0431\u0438\u0442!\n\u0411\u044b\u043b\u043e: <b>%s</b>\n\u0421\u0442\u0430\u043b\u043e: <b>%s</b> (%s)\n\u041f\u0438\u043b\u043e\u0442: %s" % (
                        data["car_name"], prev_car["time_display"], data["time_display"],
                        format_delta(data["time_ms"] - prev_car["time_ms"]), name),
                    parse_mode="HTML")
            except Exception as e:
                logger.error("holder: %s", e)

@dp.message(AddResult.waiting_for_proof, F.photo)
async def process_proof_photo_v2(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.photo[-1].file_id, "\u0444\u043e\u0442\u043e", bot)

@dp.message(AddResult.waiting_for_proof, F.video)
async def process_proof_video_v2(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.video.file_id, "\u0432\u0438\u0434\u0435\u043e", bot)

@dp.callback_query(F.data == "apply_whitelist")
async def apply_whitelist(callback: CallbackQuery, bot: Bot):
    uid = callback.from_user.id
    if await is_whitelisted(uid):
        await callback.answer("\u0423\u0436\u0435 \u0432 \u0441\u043f\u0438\u0441\u043a\u0435", show_alert=True)
        return
    name = ("@" + callback.from_user.username) if callback.from_user.username else callback.from_user.full_name
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="\u041f\u0440\u0438\u043d\u044f\u0442\u044c", callback_data="wl_yes:%s" % uid),
        InlineKeyboardButton(text="\u041e\u0442\u043a\u043b\u043e\u043d\u0438\u0442\u044c", callback_data="wl_no:%s" % uid),
    ]])
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(aid, "\u0417\u0430\u044f\u0432\u043a\u0430 \u043d\u0430 \u0434\u043e\u043f\u0443\u0441\u043a\n%s\n<code>%s</code>" % (name, uid), parse_mode="HTML", reply_markup=kb)
        except Exception as e:
            logger.error("%s", e)
    await callback.answer("\u041e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u043e", show_alert=True)

@dp.callback_query(F.data.startswith("wl_yes:"))
async def wl_yes(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split(":")[1])
    await whitelist_add(uid, callback.from_user.id)
    await callback.message.edit_text("\u0414\u043e\u0431\u0430\u0432\u043b\u0435\u043d %s" % uid)
    try:
        await callback.bot.send_message(uid, "\u0422\u0435\u0431\u0435 \u043e\u0442\u043a\u0440\u044b\u0442 \u0434\u043e\u0441\u0442\u0443\u043f \u043f\u0438\u043b\u043e\u0442\u0430")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("wl_no:"))
async def wl_no(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        return
    uid = int(callback.data.split(":")[1])
    await callback.message.edit_text("\u041e\u0442\u043a\u043b\u043e\u043d\u0435\u043d\u043e %s" % uid)
    try:
        await callback.bot.send_message(uid, "\u0417\u0430\u044f\u0432\u043a\u0430 \u043e\u0442\u043a\u043b\u043e\u043d\u0435\u043d\u0430")
    except Exception:
        pass
'''

def patch(src: str) -> str:
    if "WEEKLY_HOUR" not in src:
        src = src.replace("DAILY_MINUTE = 0\n", "DAILY_MINUTE = 0\nWEEKLY_WEEKDAY = 0\nWEEKLY_HOUR = 13\nWEEKLY_MINUTE = 0\n", 1)
    m = "async def add_result(user_id, car_id, time_ms, time_display"
    if "async def finalize_result" not in src:
        src = src.replace(m, EXTRA + "\n" + m, 1)
    if "weekly_broadcast_loop(bot)" not in src:
        src = src.replace(
            "asyncio.create_task(daily_broadcast_loop(bot))",
            "asyncio.create_task(daily_broadcast_loop(bot))\n    asyncio.create_task(weekly_broadcast_loop(bot))", 1)
    if "testweekly" not in src:
        src = src.replace(
            'await message.answer("\u2705 \u0422\u0435\u0441\u0442 \u043e\u0442\u043f\u0440\u0430\u0432\u043b\u0435\u043d.")',
            'await message.answer("daily ok")\n\n@dp.message(Command("testweekly"))\nasync def cmd_testweekly(message: Message, bot: Bot):\n    if not is_admin(message.from_user.id):\n        return\n    await send_weekly_digest(bot)\n    await message.answer("weekly ok")', 1)
    # Fully disable old proof handlers (decorator + function)
    src = src.replace(
        "@dp.message(AddResult.waiting_for_proof, F.photo)\nasync def process_proof_photo",
        "# disabled old photo\nasync def process_proof_photo_old", 1)
    src = src.replace(
        "@dp.message(AddResult.waiting_for_proof, F.video)\nasync def process_proof_video",
        "# disabled old video\nasync def process_proof_video_old", 1)
    if "apply_whitelist" not in src:
        src = src.replace(
            "    await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())\n",
            "    if not await is_whitelisted(message.from_user.id):\n"
            "        await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())\n"
            "        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=\"\u0417\u0430\u044f\u0432\u043a\u0430 \u043d\u0430 \u0434\u043e\u043f\u0443\u0441\u043a\", callback_data=\"apply_whitelist\")]])\n"
            "        await message.answer(\"\u0414\u043e\u0441\u0442\u0443\u043f:\", reply_markup=kb)\n"
            "    else:\n"
            "        await message.answer(text, parse_mode=\"HTML\", reply_markup=get_main_keyboard())\n",
            1,
        )
    return src

def main():
    print("patch load", flush=True)
    data = urllib.request.urlopen(BASE, timeout=60).read().decode("utf-8")
    data = patch(data)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
