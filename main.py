"""Bootstrap: monolith e14772 + whitelist display (name + id)."""
import ast, runpy, sys, tempfile, urllib.request

PURE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "e14772ecb0f5/main.py"
)

OLD_WL = 'async def whitelist_list():\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            "SELECT telegram_id, added_by, created_at FROM whitelist ORDER BY created_at"\n        )'
NEW_WL = 'async def whitelist_list():\n    async with pool.acquire() as conn:\n        return await conn.fetch(\n            """SELECT w.telegram_id, w.added_by, w.created_at,\n                      u.username, u.full_name\n               FROM whitelist w\n               LEFT JOIN users u ON u.telegram_id = w.telegram_id\n               ORDER BY w.created_at"""\n        )'
OLD_CMD = 'async def cmd_allows(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    rows = await whitelist_list()\n    if not rows:\n        await message.answer("Список пуст.")\n        return\n    lines = ["<b>Пилоты</b>\\n"] + [f"• <code>{r[\'telegram_id\']}</code>" for r in rows]\n    await message.answer("\\n".join(lines), parse_mode="HTML")'
NEW_CMD = 'async def cmd_allows(message: Message):\n    if not is_admin(message.from_user.id):\n        return\n    rows = await whitelist_list()\n    if not rows:\n        await message.answer("Список пуст.")\n        return\n    lines = ["<b>Белый список</b>\\n"]\n    for r in rows:\n        uid = r["telegram_id"]\n        if r["username"]:\n            who = "@" + str(r["username"]).replace("<", "").replace(">", "")\n        elif r["full_name"]:\n            who = str(r["full_name"]).replace("<", "").replace(">", "")\n        else:\n            who = "нет профиля в боте"\n        lines.append(f"• {who} — <code>{uid}</code>")\n    await message.answer("\\n".join(lines), parse_mode="HTML")'

def patch(src: str) -> str:
    if OLD_WL not in src:
        print("WARNING: whitelist_list not found", flush=True)
    else:
        src = src.replace(OLD_WL, NEW_WL, 1)
    if OLD_CMD not in src:
        print("WARNING: cmd_allows not found", flush=True)
    else:
        src = src.replace(OLD_CMD, NEW_CMD, 1)
    return src


def main():
    print("Loading pure…", flush=True)
    data = urllib.request.urlopen(PURE, timeout=60).read().decode("utf-8")
    print("Patching whitelist display…", flush=True)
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
