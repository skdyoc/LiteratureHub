"""Asset/file resolution and legacy file-status service."""
from __future__ import annotations

from pathlib import Path

from ..db import Database


class FileNotFound(LookupError):
    pass


class FileUnavailable(LookupError):
    pass


def resolve_file(cfg, db: Database, paper_id: int, kind: str) -> tuple[Path, dict]:
    """Resolve a paper's pdf/md: managed v2 mirror -> mapped path -> raw path."""
    f = db.get_file(paper_id, kind)
    if not f:
        raise FileNotFound(f"no {kind} file indexed for paper {paper_id}")
    from .. import managed_v2 as mv2
    candidates: list[Path] = []
    if kind == "pdf":
        try:
            p = mv2._managed_pdf_path(cfg, db, paper_id)
            if p:
                candidates.append(p)
        except Exception:
            pass
    elif kind == "md":
        try:
            p = mv2._managed_md_path(cfg, db, paper_id)
            if p:
                candidates.append(p)
        except Exception:
            pass
    candidates += [cfg.map_path(f["path"]), Path(f["path"])]
    for p in candidates:
        if p.is_file():
            return p, dict(f)
    raise FileUnavailable(
        f"no {kind} file available (tried title-named managed copy, "
        "mapped and raw stored path)")


def set_file_status(db: Database, file_id: int, status: str) -> bool:
    """Pure bookkeeping on a file row (never touches bytes on disk)."""
    return db.set_file_status(file_id, status)
