"""Temporary bootstrap: fetch last known-good main.py from git history."""
import runpy
import sys
import tempfile
from pathlib import Path

import urllib.request

GOOD = (
    "https://raw.githubusercontent.com/ed086818/race-bot/"
    "9b86384e02e4aa05b88030aea2bbb3325e3d124a/main.py"
)

def main():
    print("Loading known-good main.py from commit 9b86384…", flush=True)
    data = urllib.request.urlopen(GOOD, timeout=60).read()
    with tempfile.NamedTemporaryFile("wb", suffix=".py", delete=False) as f:
        f.write(data)
        path = f.name
    # Execute as __main__
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
