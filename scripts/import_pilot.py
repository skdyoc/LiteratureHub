"""CLI importer: scan a literature folder non-destructively.

Thin wrapper around ``python -m lithub import`` (same options; goes through
the shared bootstrap/WriteLease/service path instead of opening the database
itself).

Usage:
    python scripts/import_pilot.py --root <folder> [--no-enrich]
        [--report-md <path>] [--report-json <path>]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithub.cli import main as cli_main  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="paper folders root (read-only)")
    ap.add_argument("--no-enrich", action="store_true",
                    help="skip crossref/openalex enrichment (offline mode)")
    ap.add_argument("--report-md", default="")
    ap.add_argument("--report-json", default="")
    args = ap.parse_args(argv)
    cli_argv = ["import", str(args.root)]
    if args.no_enrich:
        cli_argv.append("--no-enrich")
    if args.report_md:
        cli_argv += ["--report-md", args.report_md]
    if args.report_json:
        cli_argv += ["--report-json", args.report_json]
    return cli_main(cli_argv)


if __name__ == "__main__":
    raise SystemExit(main())
