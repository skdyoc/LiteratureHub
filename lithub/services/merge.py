"""Merge / undo / duplicate-handling service."""
from __future__ import annotations

from ..db import Database


def merge_papers(db: Database, keep_id: int, drop_id: int) -> dict:
    return db.merge_papers(keep_id, drop_id)


def undo_merge(db: Database, merge_log_id: int) -> dict:
    return db.undo_merge(merge_log_id)


def list_merges(db: Database, limit: int = 50) -> list[dict]:
    return db.list_merges(limit)


def duplicate_report(db: Database) -> dict:
    return db.duplicate_report()


def suspected_pairs(db: Database, min_score: float = 0.65,
                    limit: int = 200) -> dict:
    pairs = db.suspected_pairs(min_score)
    for p in pairs:
        p["suggestion"] = db.keep_suggestion(p["a"], p["b"]) \
            if p["same_doi"] else None
    return {"count": len(pairs), "items": pairs[:limit]}


def auto_merge_same_doi(db: Database) -> dict:
    pairs = db.suspected_pairs(0.65)
    done, errors = [], []
    for p in pairs:
        if not p["same_doi"]:
            continue
        sug = db.keep_suggestion(p["a"], p["b"])
        keep, drop = (p["a"], p["b"]) if sug["keep"] == "a" else (p["b"], p["a"])
        try:
            r = db.merge_papers(keep["id"], drop["id"])
            done.append({"kept": r["kept"], "dropped": r["dropped"],
                         "merge_log_id": r["merge_log_id"]})
        except Exception as e:
            errors.append({"pair": f"{p['a']['folder']} <-> {p['b']['folder']}",
                           "detail": str(e)[:200]})
    return {"merged": len(done), "skipped_non_doi": sum(
                1 for p in pairs if not p["same_doi"]),
            "results": done, "errors": errors}


def mark_duplicate_files(db: Database) -> dict:
    return db.auto_mark_duplicate_files()


def rollback_duplicate_marks(db: Database) -> dict:
    return db.rollback_duplicate_marks()


def version_conflicts(db: Database) -> dict:
    items = db.version_conflicts()
    return {"count": len(items), "items": items}


def duplicate_file_groups(db: Database, limit: int = 100) -> dict:
    groups = db.duplicate_file_groups()
    return {"count": len(groups), "items": groups[:limit]}
