"""First-run bootstrap: create the database and (optionally) import the
default literature root configured as library.default_root. Called by
start.bat before the server starts; a no-op when the db already has papers.

Usage: python scripts/first_run.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from lithub.config import Config  # noqa: E402
from lithub.desktop import bootstrap  # noqa: E402


def main() -> int:
    return bootstrap(Config.load())


if __name__ == "__main__":
    raise SystemExit(main())
