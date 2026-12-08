"""Restore previous working bootstrap (chart + apply)."""
import runpy, sys, tempfile, urllib.request

GOOD = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "98d95473eeb805e088226c1950125427a8703507/main.py"
)

def main():
    print("Loading known-good main…", flush=True)
    data = urllib.request.urlopen(GOOD, timeout=60).read()
    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
