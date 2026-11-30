"""Restore working bootstrap from 0ebeb9cf."""
import runpy, sys, tempfile, urllib.request

GOOD = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "0ebeb9cf9f4b20ae8eb8664dbb7c270eba473234/main.py"
)

def main():
    print("Loading working bootstrap…", flush=True)
    data = urllib.request.urlopen(GOOD, timeout=60).read()
    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
