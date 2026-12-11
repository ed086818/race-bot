"""Bootstrap: load full bot from base64 parts on GitHub."""
import base64, runpy, sys, tempfile, urllib.request

PARTS = [
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p0.txt",
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p1.txt",
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p2.txt",
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p3.txt",
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p4.txt",
    "https://raw.githubusercontent.com/ed086818/race-bot/main/main_p5.txt",
]

def main():
    print("Loading bot parts…", flush=True)
    data_b64 = "".join(
        urllib.request.urlopen(u, timeout=60).read().decode("ascii") for u in PARTS
    )
    data = base64.b64decode(data_b64).decode("utf-8")
    print("OK", len(data), flush=True)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
