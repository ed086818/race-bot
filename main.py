"""Assemble full bot from part_*.py fragments and run."""
from pathlib import Path
import runpy
import sys
import tempfile

HERE = Path(__file__).resolve().parent

def main():
    parts = sorted(HERE.glob("part_*.py"), key=lambda p: p.name)
    if not parts:
        raise SystemExit("No part_*.py found")
    code = "".join(p.read_text(encoding="utf-8") for p in parts)
    with tempfile.NamedTemporaryFile("w", suffix=".py", delete=False, encoding="utf-8") as f:
        f.write(code)
        path = f.name
    sys.argv[0] = path
    runpy.run_path(path, run_name="__main__")

if __name__ == "__main__":
    main()
