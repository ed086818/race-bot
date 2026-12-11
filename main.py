"""Bootstrap: pure main from known commit + live event board UI patch."""
import ast, runpy, sys, tempfile, urllib.request

PURE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "f339721cecef/main.py"
)

def patch_live_board(src: str) -> str:
    start = src.find("async def build_event_board_text")
    end = src.find("\nclass EventAdd", start)
    if start < 0 or end < 0:
        print("WARNING: board function not found", flush=True)
        return src
    new_board = r"""async def build_event_board_text(ev, limit=50) -> str:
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

"""
    src = src[:start] + new_board + src[end:]

    old_cmd = """    text = await build_event_board_text(ev)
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
    await message.answer(text, parse_mode="HTML", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))"""
    new_cmd = """    text = await build_event_board_text(ev)
    kb = await build_event_inline_keyboard(ev, message.from_user.id)
    await message.answer(text, parse_mode="HTML", reply_markup=kb)"""
    if old_cmd in src:
        src = src.replace(old_cmd, new_cmd, 1)
    else:
        print("WARNING: cmd_event block not patched", flush=True)

    old_cb = """    text = await build_event_board_text(ev)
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
    await callback.answer()"""
    new_cb = """    text = await build_event_board_text(ev)
    kb = await build_event_inline_keyboard(ev, callback.from_user.id)
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        await callback.answer("Обновлено")
    except Exception:
        await callback.answer()"""
    if old_cb in src:
        src = src.replace(old_cb, new_cb, 1)
    else:
        print("WARNING: event_board_cb block not patched", flush=True)
    return src


def main():
    print("Loading pure…", flush=True)
    data = urllib.request.urlopen(PURE, timeout=60).read().decode("utf-8")
    print("Patching live board…", flush=True)
    data = patch_live_board(data)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    print("OK", len(data), flush=True)
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")


if __name__ == "__main__":
    main()
