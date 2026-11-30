"""Restore last known-good weekly bootstrap."""
import runpy
import sys
import tempfile
import urllib.request

GOOD = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "e5b50b399fa63917679965d5a47bd1d309c5984d/main.py"
)

def main():
    print("Loading weekly-ok bootstrap…", flush=True)
    data = urllib.request.urlopen(GOOD, timeout=60).read()
    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as f:
        f.write(data)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
