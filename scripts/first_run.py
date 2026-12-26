"""First-run bootstrap: create the database and (optionally) import the
default literature root configured as library.default_root. A no-op when the
db already has papers.

Thin wrapper around the shared AppContext (lithub.core.bootstrap) and
lithub.desktop.bootstrap (first-run import).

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


def main() -> int:
    from lithub.config import default_root
    from lithub.core.bootstrap import bootstrap as core_bootstrap
    from lithub.desktop import bootstrap as first_run_import

    ctx = core_bootstrap(default_root(), mode="write", command="first_run",
                         activate=False, allow_real_data=True)
    try:
        return first_run_import(ctx.cfg, ctx=ctx)
    finally:
        ctx.close()


if __name__ == "__main__":
    raise SystemExit(main())
