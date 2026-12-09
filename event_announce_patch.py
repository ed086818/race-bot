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

            now = datetime.now(EVENT_TZ)
            starts = ev["starts_at"]
            if starts.tzinfo is None:
                starts = starts.replace(tzinfo=EVENT_TZ)
            ends = ev["ends_at"]
            if ends.tzinfo is None:
                ends = ends.replace(tzinfo=EVENT_TZ)

            # --- START ---
            if not ev.get("start_announced") and now >= starts:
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
                    logger.info("Event FINISH announce sent id=%s", ev["id"])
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
