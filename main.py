"""Bootstrap: known-good base + Civic EK9 event inject."""
import ast, runpy, sys, tempfile, urllib.request

BASE = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "98d95473eeb805e088226c1950125427a8703507/main.py"
)
EVENT = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "main/event_inject.py"
)

def apply_event(data: str, event_code: str) -> str:
    if "ensure_event_tables" in data:
        return data
    marker = "async def add_result(user_id, car_id, time_ms, time_display"
    if marker in data:
        data = data.replace(marker, event_code + "\n" + marker, 1)
    old_kb = '[KeyboardButton(text="📋 Мои результаты"), KeyboardButton(text="📊 Статистика")],'
    new_kb = (
        '[KeyboardButton(text="📋 Мои результаты"), KeyboardButton(text="📊 Статистика")],\n'
        '            [KeyboardButton(text="🏁 Ивент")],'
    )
    if old_kb in data and "🏁 Ивент" not in data:
        data = data.replace(old_kb, new_kb, 1)
    needle = 'logger.info("PostgreSQL база инициализирована")'
    if needle in data and "await ensure_event_tables()" not in data:
        data = data.replace(needle, needle + "\n    await ensure_event_tables()", 1)
    data = data.replace("/allow /deny /allows", "/allow /deny /allows /event_announce", 1)
    return data

def main():
    print("Loading base…", flush=True)
    data = urllib.request.urlopen(BASE, timeout=60).read().decode("utf-8")
    print("Loading event inject…", flush=True)
    event_code = urllib.request.urlopen(EVENT, timeout=60).read().decode("utf-8")
    data = apply_event(data, event_code)
    ast.parse(data)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    print("OK", len(data), flush=True)
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
