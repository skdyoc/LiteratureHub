"""Phase-5 managed attachment library (data/library/{folder}/).

Rules:
- originals under the source trees are NEVER modified/moved - adoption and
  import-with-copy both COPY into the managed root;
- purge (remove-with-attachments) deletes ONLY inside the managed root;
  every candidate path is validated to resolve strictly under it (rejects
  '..' escapes and absolute injections);
- copies are idempotent: skipped when the managed file already exists with
  the same sha256.
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .config import Config
from .db import Database
from .importer import sha256_of

MANAGED_KINDS = ("pdf", "md", "image")   # layout/json stay referenced


def managed_root(cfg: Config) -> Path:
    return cfg.root / "data" / "library"


_MAX_FOLDER = 120  # windows path budget inside the managed library


def _safe_folder(folder: str) -> str:
    f = folder.replace("..", "__")
    return f[:_MAX_FOLDER].rstrip(" ._") or "unnamed"


def managed_path_for(cfg: Config, folder: str, rel_path: str) -> Path:
    root = managed_root(cfg)
    p = (root / _safe_folder(folder) / rel_path).resolve()
    if not p.is_relative_to(root.resolve()):  # hard guard, never serve out
        raise ValueError(f"path escapes managed root: {rel_path}")
    return p


def _copy_one(src: Path, dst: Path, sha: str) -> str:
    """copy/skip decision by hash. Returns 'copied'|'skipped_same'."""
    if dst.is_file():
        try:
            if sha256_of(dst) == sha:
                return "skipped_same"
        except OSError:
            pass
        dst.unlink()          # different bytes: replace with current original
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    return "copied"


def adopt_paper(cfg: Config, db: Database, paper_id: int) -> dict:
    """Copy a paper's pdf/md/image assets into the managed library (idempotent
    by sha) and flag the file rows as managed."""
    row = db.paper_row(paper_id)
    if not row:
        raise KeyError("paper not found")
    folder = row["folder"]
    copied = skipped = 0
    bytes_copied = 0
    flagged = []
    q = ("SELECT * FROM files WHERE paper_id=? AND kind IN "
         f"({','.join('?' * len(MANAGED_KINDS))}) ORDER BY kind")
    for f in db._conn.execute(q, (paper_id, *MANAGED_KINDS)):
        src = Path(f["path"])
        if not src.is_file():
            src = cfg.map_path(f["path"])
            if not src.is_file():
                continue
        dst = managed_path_for(cfg, folder, f["rel_path"])
        res = _copy_one(src, dst, f["sha256"])
        if res == "copied":
            copied += 1
            bytes_copied += f["size"]
        else:
            skipped += 1
        if not f["managed"]:
            db.set_file_managed(f["id"], 1)
            flagged.append(f["id"])
    return {"folder": folder, "copied": copied, "skipped_same": skipped,
            "bytes_copied": bytes_copied, "newly_flagged": len(flagged)}


def adopt_papers(cfg: Config, db: Database, paper_ids: list[int] | None) -> dict:
    ids = paper_ids
    if ids is None:
        ids = [r["id"] for r in db.list_papers(sort="title_asc")]
    results, errors = [], []
    total_c = total_b = 0
    for pid in ids:
        try:
            r = adopt_paper(cfg, db, pid)
            results.append(r)
            total_c += r["copied"]
            total_b += r["bytes_copied"]
        except Exception as e:
            errors.append({"paper_id": pid, "detail": str(e)[:150]})
    db.create_job("library_adopt", None, "done",
                  f"papers={len(results)} copied={total_c} "
                  f"bytes={total_b} errors={len(errors)}")
    return {"papers": len(results), "files_copied": total_c,
            "bytes_copied": total_b, "errors": errors}


def purge_managed(cfg: Config, db: Database, paper_id: int) -> dict:
    """Delete the paper's managed attachment directory - strictly inside the
    managed root. Originals are never touched."""
    row = db.paper_row(paper_id)
    if not row:
        raise KeyError("paper not found")
    root = managed_root(cfg).resolve()
    target = (root / _safe_folder(row["folder"])).resolve()
    if not target.is_relative_to(root):
        raise ValueError("folder escapes managed root")
    removed = 0
    if target.is_dir():
        for f in target.rglob("*"):
            if f.is_file():
                try:
                    f.chmod(0o666)
                except OSError:
                    pass
                f.unlink()
                removed += 1
        for d in sorted((p for p in target.rglob("*") if p.is_dir()),
                        key=lambda p: -len(p.parts)):
            d.rmdir()
        if target.exists():
            target.rmdir()
    with db.tx() as c:
        c.execute("UPDATE files SET managed=0 WHERE paper_id=?", (paper_id,))
    return {"folder": row["folder"], "files_removed": removed,
            "dir_removed": not target.exists()}
