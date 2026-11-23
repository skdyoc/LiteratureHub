"""CLI importer: scan a literature folder non-destructively.

Usage:
    python scripts/import_pilot.py --root <folder> [--no-enrich]
        [--report-md <path>] [--report-json <path>]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lithub.config import Config  # noqa: E402
from lithub.db import Database  # noqa: E402
from lithub.importer import import_root, report_json_path, report_markdown  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="paper folders root (read-only)")
    ap.add_argument("--no-enrich", action="store_true",
                    help="skip crossref/openalex enrichment (offline mode)")
    ap.add_argument("--report-md", default="")
    ap.add_argument("--report-json", default="")
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    cfg = Config.load()
    db = Database(cfg.db_path())
    report = import_root(
        Path(args.root), db, enrich=not args.no_enrich,
        crossref_mailto=cfg.get("connectors.crossref.mailto"),
        openalex_mailto=cfg.get("connectors.openalex.mailto"))

    for p in report.papers:
        print(f"[{p.folder}] created={p.created} files={p.files_seen}/new {p.files_new} "
              f"fields={','.join(p.fields_set)} "
              f"crossref={report_dict(p.enrich, 'crossref')} openalex={report_dict(p.enrich, 'openalex')}")
    print(f"papers={len(report.papers)} errors={len(report.errors)} "
          f"dup_files={len(report.duplicates.get('duplicate_files', []))} "
          f"dup_dois={len(report.duplicates.get('duplicate_dois', []))}")
    for e in report.errors:
        print("ERROR:", e)

    if args.report_md:
        Path(args.report_md).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report_md).write_text(report_markdown(report), encoding="utf-8")
        print("markdown report ->", args.report_md)
    if args.report_json:
        Path(args.report_json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report_json).write_text(report_json_path(report), encoding="utf-8")
        print("json report ->", args.report_json)
    return 0 if not report.errors else 1


def report_dict(enrich: dict, key: str) -> str:
    v = enrich.get(key)
    if not v:
        return "-"
    return f"{v.get('status', '?')}({len(v.get('applied', {})) if isinstance(v.get('applied'), dict) else v.get('status', '')})"


if __name__ == "__main__":
    raise SystemExit(main())
