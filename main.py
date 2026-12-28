"""Bootstrap: e14772 + deny revoke + whitelist names + top best per pilot+car."""
import ast, runpy, sys, tempfile, urllib.request

PURE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "e14772ecb0f5/main.py"
)

OLD_REMOVE = 'async def whitelist_remove(telegram_id: int) -> bool:\n    if telegram_id in ADMIN_IDS:\n        return False\n    async with pool.acquire() as conn:\n        res = await conn.execute("DELETE FROM whitelist WHERE telegram_id = $1", telegram_id)\n        return res == "DELETE 1"\n\nasync def whitelist_list():'
NEW_REMOVE = 'async def whitelist_remove(telegram_id: int) -> bool:\n    if telegram_id in ADMIN_IDS:\n        return False\n    async with pool.acquire() as conn:\n        res = await conn.execute("DELETE FROM whitelist WHERE telegram_id = $1", telegram_id)\n        return res == "DELETE 1"\n\nasync def revoke_access(user_id: int) -> None:\n    """Сбросить trial/paid — после /deny нельзя снова писать круги без оплаты."""\n    if user_id in ADMIN_IDS:\n        return\n    async with pool.acquire() as conn:\n        await conn.execute(\n            """INSERT INTO access (user_id, trial_until, paid_until)\n               VALUES ($1, NOW() - interval \'1 day\', NOW() - interval \'1 day\')\n               ON CONFLICT (user_id) DO UPDATE SET\n                 trial_until = NOW() - interval \'1 day\',\n                 paid_until = NOW() - interval \'1 day\'""",\n            user_id,\n        )\n\nasync def whitelist_list():'
OLD_WL = 'async def whitelist_list():\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            "SELECT telegram_id, added_by, created_at FROM whitelist ORDER BY created_at"\n        )'
NEW_WL = 'async def whitelist_list():\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            """SELECT w.telegram_id, w.added_by, w.created_at,\n                      u.username, u.full_name\n               FROM whitelist w\n               LEFT JOIN users u ON u.telegram_id = w.telegram_id\n               ORDER BY w.created_at"""\n        )'
OLD_ALLOWS = 'async def cmd_allows(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    rows = await whitelist_list()\n    if not rows:\n        await message.answer("Список пуст.")\n        return\n    lines = ["<b>Пилоты</b>\\n"] + [f"• <code>{r[\'telegram_id\']}</code>" for r in rows]\n    await message.answer("\\n".join(lines), parse_mode="HTML")'
NEW_ALLOWS = 'async def cmd_allows(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    rows = await whitelist_list()\n    if not rows:\n        await message.answer("Список пуст.")\n        return\n    lines = ["<b>Белый список</b>\\n"]\n    for r in rows:\n        uid = r["telegram_id"]\n        if r["username"]:\n            who = "@" + str(r["username"]).replace("<", "").replace(">", "")\n        elif r["full_name"]:\n            who = str(r["full_name"]).replace("<", "").replace(">", "")\n        else:\n            who = "нет профиля в боте"\n        lines.append(f"• {who} — <code>{uid}</code>")\n    await message.answer("\\n".join(lines), parse_mode="HTML")'
OLD_DENY = 'async def cmd_deny(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    args = message.text.split(maxsplit=1)\n    if len(args) < 2 or not args[1].strip().lstrip("-").isdigit():\n        await message.answer("Использование: <code>/deny TELEGRAM_ID</code>", parse_mode="HTML")\n        return\n    uid = int(args[1].strip())\n    if uid in ADMIN_IDS:\n        await message.answer("Админа нельзя убрать.")\n        return\n    ok = await whitelist_remove(uid)\n    await message.answer(f"✅ Убран." if ok else "Не был в списке.")'
NEW_DENY = 'async def cmd_deny(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    args = message.text.split(maxsplit=1)\n    if len(args) < 2 or not args[1].strip().lstrip("-").isdigit():\n        await message.answer("Использование: <code>/deny TELEGRAM_ID</code>", parse_mode="HTML")\n        return\n    uid = int(args[1].strip())\n    if uid in ADMIN_IDS:\n        await message.answer("Админа нельзя убрать.")\n        return\n    ok = await whitelist_remove(uid)\n    await revoke_access(uid)\n    await message.answer(\n        "✅ Убран из whitelist, доступ к добавлению сброшен." if ok\n        else "Не был в whitelist — доступ к добавлению всё равно сброшен."\n    )'
OLD_FIN = 'async def finalize_result(message: Message, state: FSMContext, proof_file_id: str, proof_type: str, bot: Bot):\n    data = await state.get_data()\n    user_id = message.from_user.id\n    await get_or_create_user(user_id, message.from_user.username, message.from_user.full_name or "")\n    car_class = data.get("car_class")'
NEW_FIN = 'async def finalize_result(message: Message, state: FSMContext, proof_file_id: str, proof_type: str, bot: Bot):\n    data = await state.get_data()\n    user_id = message.from_user.id\n    kind, until = await get_access_status(user_id)\n    if kind == "expired":\n        await state.clear()\n        await message.answer(\n            header("⭐", "Нужен доступ") + "\\n" + access_text(kind, until),\n            parse_mode="HTML",\n            reply_markup=access_kb(kind),\n        )\n        return\n    await get_or_create_user(user_id, message.from_user.username, message.from_user.full_name or "")\n    car_class = data.get("car_class")'
OLD_TOP = 'async def get_top(limit=15, season=None, car_class="all"):\n    if season is None:\n        season = SEASON_CURRENT\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            """SELECT r.user_id, r.time_ms, r.time_display, r.car_class, c.name_original as car, u.username, u.full_name\n               FROM results r JOIN cars c ON c.id=r.car_id JOIN users u ON u.telegram_id=r.user_id\n               WHERE r.track=$1 AND r.season=$2""" + class_sql(car_class) + """\n               ORDER BY r.time_ms ASC LIMIT $3""", TRACK, season, limit)'
NEW_TOP = 'async def get_top(limit=15, season=None, car_class="all"):\n    """Топ: лучший круг каждой пары пилот+машина (без дублей одного гонщика на одном авто)."""\n    if season is None:\n        season = SEASON_CURRENT\n    cls = class_sql(car_class)\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            """SELECT user_id, time_ms, time_display, car_class, car, username, full_name FROM (\n                 SELECT DISTINCT ON (r.user_id, r.car_id)\n                        r.user_id, r.time_ms, r.time_display, r.car_class,\n                        c.name_original AS car, u.username, u.full_name\n                 FROM results r\n                 JOIN cars c ON c.id = r.car_id\n                 JOIN users u ON u.telegram_id = r.user_id\n                 WHERE r.track = $1 AND r.season = $2""" + cls + """\n                 ORDER BY r.user_id, r.car_id, r.time_ms ASC\n               ) best\n               ORDER BY time_ms ASC\n               LIMIT $3""",\n            TRACK, season, limit,\n        )'

def patch(src: str) -> str:
    for old, new in [
        (OLD_REMOVE, NEW_REMOVE),
        (OLD_WL, NEW_WL),
        (OLD_ALLOWS, NEW_ALLOWS),
        (OLD_DENY, NEW_DENY),
        (OLD_FIN, NEW_FIN),
        (OLD_TOP, NEW_TOP),
    ]:
        if old not in src:
            print("WARNING: patch fragment not found", old[:70], flush=True)
        else:
            src = src.replace(old, new, 1)
    return src


def main():
    print("Loading pure…", flush=True)
    data = urllib.request.urlopen(PURE, timeout=60).read().decode("utf-8")
    print("Patching…", flush=True)
    data = patch(data)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    print("OK", len(data), flush=True)
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")


if __name__ == "__main__":
    main()
