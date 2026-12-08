# ===== EVENT ANNOUNCE PATCH =====
def build_event_announce_text(ev, kind: str = "info") -> str:
    starts = ev["starts_at"].astimezone(EVENT_TZ).strftime("%d.%m %H:%M")
    ends = ev["ends_at"].astimezone(EVENT_TZ).strftime("%d.%m %H:%M")
    header = "🏁 <b>ОФИЦИАЛЬНЫЙ СТАРТ</b>\n" if kind == "start" else "🏁 <b>АНОНС ИВЕНТА</b>\n"
    return (
        f"{header}"
        f"<b>{ev['title']}</b>\n\n"
        f"🏎 Машина: только <b>{ev['car_name']}</b> (сток)\n"
        f"🎁 Приз: <b>{ev['prize']}</b>\n"
        f"📍 Трасса: {TRACK} (CPM2)\n"
        f"⏱ {starts} → {ends} МСК (5 дней)\n\n"
        f"<b>Правила</b>\n"
        f"1. Участвуют только пилоты из whitelist\n"
        f"2. Регистрация обязательна: «🏁 Ивент» → «Зарегистрироваться»\n"
        f"3. Только сток Honda Civic EK9 — без тюнинга\n"
        f"4. Скриншот круга обязателен\n"
        f"5. Время идёт в рейтинг ивента и в общий рейтинг\n"
        f"   (машина: Honda Civic EK9 stock)\n"
        f"6. Победитель — лучший чистый круг за 5 дней\n\n"
        f"<b>Как сдать круг</b>\n"
        f"«🏁 Ивент» → «➕ Сдать круг (EK9)» → время → скрин\n\n"
        f"Регистрация открыта. Удачи на Зелёном аду! 🔥"
    )

async def mark_event_start_announced(event_id: int):
    async with pool.acquire() as conn:
        try:
            await conn.execute(
                "ALTER TABLE events ADD COLUMN IF NOT EXISTS start_announced BOOLEAN DEFAULT FALSE"
            )
        except Exception:
            pass
        await conn.execute(
            "UPDATE events SET start_announced = TRUE WHERE id = $1",
            event_id,
        )

async def event_start_announce_loop(bot: Bot):
    while True:
        try:
            await ensure_event_tables()
            try:
                async with pool.acquire() as conn:
                    await conn.execute(
                        "ALTER TABLE events ADD COLUMN IF NOT EXISTS start_announced BOOLEAN DEFAULT FALSE"
                    )
            except Exception:
                pass
            ev = await get_active_event()
            if ev and not ev.get("start_announced"):
                now = datetime.now(EVENT_TZ)
                if now >= ev["starts_at"] and now <= ev["ends_at"]:
                    text = build_event_announce_text(ev, kind="start")
                    try:
                        await bot.send_message(
                            DAILY_CHAT_ID, text, parse_mode="HTML",
                            message_thread_id=DAILY_THREAD_ID,
                        )
                        logger.info("Event start announce sent for event %s", ev["id"])
                    except Exception as e:
                        logger.error("event start announce send: %s", e)
                    await mark_event_start_announced(ev["id"])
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
    kind = "start" if status == "live" else "info"
    text = build_event_announce_text(ev, kind=kind)
    try:
        await bot.send_message(
            DAILY_CHAT_ID, text, parse_mode="HTML",
            message_thread_id=DAILY_THREAD_ID,
        )
        await message.answer("Анонс отправлен.")
    except Exception as e:
        await message.answer(f"Ошибка: {e}")
