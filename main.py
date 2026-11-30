"""Load known-good bot and inject weekly + PB + whitelist apply."""
import ast
import runpy
import sys
import tempfile

import urllib.request

BASE_URL = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
)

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
        extra.append("🆕 Первый результат в сезоне!")
    elif data["time_ms"] < prev_pb:
        extra.append(f"🔥 <b>Личный рекорд!</b> Улучшение: <b>{format_delta(data['time_ms'] - prev_pb)}</b>")
    is_car_record = prev_car is None or data["time_ms"] < prev_car["time_ms"]
    if is_car_record:
        extra.append(f"🏎 <b>Рекорд машины</b> «{data['car_name']}»!")
    extra_txt = ("\n" + "\n".join(extra)) if extra else ""
    await message.answer(
        f"✅ Сохранено!\n🏎 <b>{data['car_name']}</b>\n⏱ {data['time_display']}\n"
        f"📂 {SEASON_LABELS[SEASON_CURRENT]}\n📎 {proof_type}{extra_txt}{facts}",
        parse_mode="HTML", reply_markup=get_main_keyboard())
    if is_car_record:
        name = f"@{message.from_user.username}" if message.from_user.username else message.from_user.full_name
        prev_txt = f" (было {prev_car['time_display']})" if prev_car else ""
        try:
            await bot.send_message(
                chat_id=DAILY_CHAT_ID,
                message_thread_id=DAILY_THREAD_ID,
                text=(
                    f"🏆 <b>Новый рекорд машины!</b>\n"
                    f"🏎 {data['car_name']}\n"
                    f"⏱ <b>{data['time_display']}</b>{prev_txt}\n"
                    f"👤 {name}\n"
                    f"<i>{SEASON_LABELS[SEASON_CURRENT]}</i>"
                ),
                parse_mode="HTML",
            )
        except Exception as e:
            logger.error("group car record notify: %s", e)
        if prev_car and prev_car["telegram_id"] != user_id:
            try:
                beaten_by = name
                await bot.send_message(
                    prev_car["telegram_id"],
                    (
                        f"⚡ Твой рекорд на <b>{data['car_name']}</b> побит!\n"
                        f"Было: <b>{prev_car['time_display']}</b>\n"
                        f"Стало: <b>{data['time_display']}</b> ({format_delta(data['time_ms'] - prev_car['time_ms'])})\n"
                        f"Пилот: {beaten_by}"
                    ),
                    parse_mode="HTML",
                )
            except Exception as e:
                logger.error("notify previous holder: %s", e)
'''


def apply_patches(src: str) -> str:
    if "WEEKLY_HOUR" not in src:
        src = src.replace(
            "DAILY_MINUTE = 0\n",
            "DAILY_MINUTE = 0\nWEEKLY_WEEKDAY = 0\nWEEKLY_HOUR = 13\nWEEKLY_MINUTE = 0\n",
            1,
        )

    marker = "async def add_result(user_id, car_id, time_ms, time_display"
    if "async def finalize_result" not in src and marker in src:
        src = src.replace(marker, PATCH_HELPERS + "\n" + marker, 1)

    if "weekly_broadcast_loop(bot)" not in src:
        src = src.replace(
            "asyncio.create_task(daily_broadcast_loop(bot))",
            "asyncio.create_task(daily_broadcast_loop(bot))\n    asyncio.create_task(weekly_broadcast_loop(bot))",
            1,
        )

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

    # Replace photo handler
    old_photo = '''@dp.message(AddResult.waiting_for_proof, F.photo)
async def process_proof_photo(message: Message, state: FSMContext):
    data = await state.get_data()
    await get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name or "")
    await add_result(message.from_user.id, data["car_id"], data["time_ms"], data["time_display"], message.photo[-1].file_id, "photo")
    await state.clear()
    facts = await build_result_facts(data["time_ms"])
    await message.answer(
        f"✅ Сохранено!\n🏎 <b>{data['car_name']}</b>\n⏱ {data['time_display']}\n"
        f"📂 {SEASON_LABELS[SEASON_CURRENT]}\n📎 фото{facts}",
        parse_mode="HTML", reply_markup=get_main_keyboard())'''

    new_photo = '''@dp.message(AddResult.waiting_for_proof, F.photo)
async def process_proof_photo(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.photo[-1].file_id, "фото", bot)'''

    if old_photo in src:
        src = src.replace(old_photo, new_photo)

    old_video = '''@dp.message(AddResult.waiting_for_proof, F.video)
async def process_proof_video(message: Message, state: FSMContext):
    data = await state.get_data()
    await get_or_create_user(message.from_user.id, message.from_user.username, message.from_user.full_name or "")
    await add_result(message.from_user.id, data["car_id"], data["time_ms"], data["time_display"], message.video.file_id, "video")
    await state.clear()
    facts = await build_result_facts(data["time_ms"])
    await message.answer(
        f"✅ Сохранено!\n🏎 <b>{data['car_name']}</b>\n⏱ {data['time_display']}\n"
        f"📂 {SEASON_LABELS[SEASON_CURRENT]}\n📎 видео{facts}",
        parse_mode="HTML", reply_markup=get_main_keyboard())'''

    new_video = '''@dp.message(AddResult.waiting_for_proof, F.video)
async def process_proof_video(message: Message, state: FSMContext, bot: Bot):
    await finalize_result(message, state, message.video.file_id, "видео", bot)'''

    if old_video in src:
        src = src.replace(old_video, new_video)

    # Whitelist apply on /start for non-pilots
    old_start_end = '''    if is_admin(message.from_user.id):
        text += "\n\n🔧 Админ: /editcar /delcar /delresult /testdaily /allow /deny /allows"
    await message.answer(text, parse_mode="HTML", reply_markup=get_main_keyboard())'''

    new_start_end = '''    if is_admin(message.from_user.id):
        text += "\n\n🔧 Админ: /editcar /delcar /delresult /testdaily /testweekly /allow /deny /allows"
    if not await is_whitelisted(message.from_user.id):
        text += "\n\nЧтобы добавлять результаты — подай заявку:"
        await message.answer(text, parse_mode="HTML", reply_markup=get_main_keyboard())
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📝 Заявка на допуск", callback_data="apply_whitelist")],
        ])
        await message.answer("Доступ на запись:", reply_markup=kb)
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=get_main_keyboard())'''

    if old_start_end in src and "apply_whitelist" not in src:
        src = src.replace(old_start_end, new_start_end)

    # Apply handlers after /allows
    if "apply_whitelist" not in src or "wl_yes:" not in src:
        inject = '''

@dp.callback_query(F.data == "apply_whitelist")
async def apply_whitelist(callback: CallbackQuery, bot: Bot):
    uid = callback.from_user.id
    if await is_whitelisted(uid):
        await callback.answer("Ты уже в списке пилотов", show_alert=True)
        return
    name = f"@{callback.from_user.username}" if callback.from_user.username else callback.from_user.full_name
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Принять", callback_data=f"wl_yes:{uid}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"wl_no:{uid}"),
    ]])
    for aid in ADMIN_IDS:
        try:
            await bot.send_message(
                aid,
                f"📝 <b>Заявка на допуск</b>\n👤 {name}\nID: <code>{uid}</code>",
                parse_mode="HTML",
                reply_markup=kb,
            )
        except Exception as e:
            logger.error("apply to admin %s: %s", aid, e)
    await callback.answer("Заявка отправлена админу", show_alert=True)
    try:
        await callback.message.edit_text("Заявка отправлена. Жди решения админа.")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("wl_yes:"))
async def wl_yes(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    uid = int(callback.data.split(":")[1])
    await whitelist_add(uid, callback.from_user.id)
    await callback.message.edit_text(f"✅ <code>{uid}</code> добавлен в пилоты.", parse_mode="HTML")
    await callback.answer("Добавлен")
    try:
        await callback.bot.send_message(uid, "✅ Тебе открыт доступ пилота. Можно добавлять результаты!")
    except Exception:
        pass

@dp.callback_query(F.data.startswith("wl_no:"))
async def wl_no(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔", show_alert=True)
        return
    uid = int(callback.data.split(":")[1])
    await callback.message.edit_text(f"Заявка <code>{uid}</code> отклонена.", parse_mode="HTML")
    await callback.answer("Отклонено")
    try:
        await callback.bot.send_message(uid, "Заявка на допуск отклонена.")
    except Exception:
        pass
'''
        # insert before @dp.message(Command("add"))
        add_marker = '@dp.message(Command("add"))'
        if add_marker in src and "wl_yes:" not in src:
            src = src.replace(add_marker, inject + "\n" + add_marker, 1)

    return src


def main():
    print("Loading base + PB/weekly/apply patches…", flush=True)
    data = urllib.request.urlopen(BASE_URL, timeout=60).read().decode("utf-8")
    data = apply_patches(data)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")


if __name__ == "__main__":
    main()
