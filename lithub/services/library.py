"""Groups and managed-library service (adopt / migrate / verify)."""
from __future__ import annotations

import json

from ..db import Database


# ---------------------------------------------------------------- groups
def list_groups(db: Database, kind: str | None = None) -> list[dict]:
    groups = db.list_groups()
    if kind:
        groups = [g for g in groups if g["kind"] == kind]
    return groups


def create_group(db: Database, name: str, kind: str = "manual",
                 criteria: dict | None = None) -> dict:
    gid = db.create_group(name, kind, criteria or {})
    return {"group_id": gid, **db.group_row(gid)}


def update_group(db: Database, group_id: int, body: dict) -> dict | None:
    from .smart_groups import validate
    with db.tx() as c:
        row = db.group_row(group_id)
        if not row:
            return None
        if "criteria" in body and row["kind"] == "smart":
            validate(db, body["criteria"], editing=group_id)
            c.execute("UPDATE groups SET criteria=? WHERE id=?",
                      (json.dumps(body["criteria"], ensure_ascii=False), group_id))
        if body.get("name"):
            db.rename_group(group_id, body["name"])
    return db.group_row(group_id)


def delete_group(db: Database, group_id: int) -> bool:
    return db.delete_group(group_id)


def group_papers(db: Database, group_id: int, paper_ids: list[int],
                 action: str = "add") -> dict | None:
    if not db.group_row(group_id):
        return None
    n = (db.group_add_papers(group_id, paper_ids) if action == "add"
         else db.group_remove_papers(group_id, paper_ids))
    return {"changed": n}


# ---------------------------------------------------------------- managed library
def library_adopt(cfg, db: Database, paper_ids: list[int] | None = None) -> dict:
    from .. import managed_v2 as mv2
    if paper_ids is None:
        return mv2.migrate_all(cfg, db)
    stats = {"total": len(paper_ids), "pdf_copied": 0, "pdf_skipped": 0,
             "pdf_missing": 0, "md_copied": 0, "md_skipped": 0,
             "no_pdf_papers": [], "errors": []}
    for pid in paper_ids:
        try:
            r = mv2.migrate_paper(cfg, db, pid)
            if r["pdf"] == "copied":
                stats["pdf_copied"] += 1
            elif r["pdf"] == "skipped_same":
                stats["pdf_skipped"] += 1
            elif r["pdf"] in (None, "source_missing"):
                stats["pdf_missing"] += 1
            if r["md"] == "copied":
                stats["md_copied"] += 1
            elif r["md"] == "skipped_same":
                stats["md_skipped"] += 1
        except Exception as e:
            stats["errors"].append({"paper_id": pid, "detail": str(e)[:200]})
    return stats


def library_migrate(cfg, db: Database) -> dict:
    from .. import managed_v2 as mv2
    stats = mv2.migrate_all(cfg, db)
    stats["bytes_library"] = sum(
        f.stat().st_size for f in mv2.library_root(cfg).glob("*.pdf")
        if f.is_file())
    stats["bytes_mineru"] = sum(
        f.stat().st_size for f in mv2.mineru_root(cfg).glob("*.md")
        if f.is_file())
    return stats


def library_verify(cfg, db: Database) -> dict:
    from .. import managed_v2 as mv2
    return mv2.verify_library(cfg, db)
