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

async def build_event_board_text(ev, limit=15) -> str:
    status = await event_status(ev)
    rows = await get_event_leaderboard(ev["id"], limit=limit)
    rows = sorted(rows, key=lambda r: r["time_ms"])[:limit]
    lines = [
        f"🏁 <b>{ev['title']}</b>",
        f"🏎 {ev['car_name']} · {TRACK}",
        f"🎁 Приз: <b>{ev['prize']}</b>",
    ]
    if status == "upcoming":
        lines.append(f"⏱ Старт: {ev['starts_at'].astimezone(EVENT_TZ).strftime('%d.%m %H:%M МСК')}")
        lines.append(f"До старта: {format_event_remaining(ev)}")
    elif status == "live":
        lines.append(f"🔴 <b>Идёт</b> · осталось {format_event_remaining(ev)}")
    else:
        lines.append("⏹ <b>Завершён</b>")
    lines.append("")
    if not rows:
        lines.append("Пока нет результатов.")
    else:
        for i, r in enumerate(rows, 1):
            name = f"@{r['username']}" if r["username"] else r["full_name"]
            medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(i, f"{i}.")
            lines.append(f"{medal} <b>{r['time_display']}</b> — {name}")
    return "\n".join(lines)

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
        await message.answer("Ивент только для whitelist. Нажми «Подать заявку» в /start.")
        return
    text = await build_event_board_text(ev)
    uid = message.from_user.id
    buttons = []
    status = await event_status(ev)
    reg = await is_event_registered(ev["id"], uid)
    if status != "finished":
        if not reg:
            buttons.append([InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data=f"event_reg:{ev['id']}")])
        else:
            if status == "live":
                buttons.append([InlineKeyboardButton(text="➕ Сдать круг (EK9)", callback_data=f"event_add:{ev['id']}")])
            buttons.append([InlineKeyboardButton(text="📋 Мой лучший", callback_data=f"event_my:{ev['id']}")])
    buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=f"event_board:{ev['id']}")])
    await message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@dp.callback_query(F.data.startswith("event_board:"))
async def event_board_cb(callback: CallbackQuery):
    eid = int(callback.data.split(":")[1])
    ev = await get_active_event()
    if not ev or ev["id"] != eid:
        await callback.answer("Ивент недоступен", show_alert=True)
        return
    text = await build_event_board_text(ev)
    uid = callback.from_user.id
    buttons = []
    status = await event_status(ev)
    reg = await is_event_registered(ev["id"], uid)
    if status != "finished" and await is_whitelisted(uid):
        if not reg:
            buttons.append([InlineKeyboardButton(text="✅ Зарегистрироваться", callback_data=f"event_reg:{ev['id']}")])
        elif status == "live":
            buttons.append([InlineKeyboardButton(text="➕ Сдать круг (EK9)", callback_data=f"event_add:{ev['id']}")])
    buttons.append([InlineKeyboardButton(text="🔄 Обновить", callback_data=f"event_board:{ev['id']}")])
    await callback.message.edit_text(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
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
async def event_proof_need_photo(message: Message):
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


@dp.message(Command("event_announce"))
async def cmd_event_announce(message: Message, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    ev = await get_active_event()
    if not ev:
        await message.answer("Нет активного ивента.")
        return
    text = (
        f"🏁 <b>{ev['title']}</b>\n"
        f"🏎 Только <b>{ev['car_name']}</b> (сток)\n"
        f"🎁 Приз: <b>{ev['prize']}</b>\n"
        f"⏱ {ev['starts_at'].astimezone(EVENT_TZ).strftime('%d.%m %H:%M')} → "
        f"{ev['ends_at'].astimezone(EVENT_TZ).strftime('%d.%m %H:%M')} МСК\n\n"
        f"Участие: whitelist → «🏁 Ивент» → регистрация → сдача круга.\n"
        f"Скрин обязателен. Круг также идёт в общий рейтинг."
    )
    try:
        await bot.send_message(DAILY_CHAT_ID, text, parse_mode="HTML", message_thread_id=DAILY_THREAD_ID)
        await message.answer("Анонс отправлен.")
    except Exception as e:
        await message.answer(f"Ошибка: {e}")
