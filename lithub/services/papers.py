"""Papers / search service: list, detail, edit, tags, delete, citations."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .. import citations as cite
from ..db import Database
from . import assets as assets_service

EDITABLE = {"title", "year", "journal", "volume", "issue", "pages", "doi",
            "abstract", "keywords", "notes", "authors", "kind"}


class PaperNotFound(LookupError):
    def __init__(self, paper_id: int):
        super().__init__(f"paper {paper_id} not found")
        self.paper_id = paper_id


class PaperConflict(RuntimeError):
    def __init__(self, paper_id: int, expected: str, actual: str):
        super().__init__(f"paper {paper_id} changed since it was loaded")
        self.paper_id = paper_id
        self.expected = expected
        self.actual = actual


def _stage_v2_managed(cfg, db: Database, paper_id: int, staged: list, trash: Path):
    """Move verified, exclusively owned managed files into a private staging tree."""
    from ..asset_store import AssetStore, _file_meta, _io_path
    from .. import pathnorm

    store = AssetStore(cfg, db, root=cfg.root)
    c = db._conn
    ids = {str(row[0]) for row in c.execute(
        "WITH RECURSIVE linked(id) AS (SELECT asset_id FROM paper_assets "
        "WHERE paper_id=? AND status<>'superseded' UNION "
        "SELECT ac.child_asset_id FROM asset_components ac "
        "JOIN linked l ON ac.parent_asset_id=l.id) SELECT id FROM linked", (paper_id,))}
    shared = {str(row[0]) for row in c.execute(
        "SELECT DISTINCT asset_id FROM paper_assets WHERE paper_id<>?", (paper_id,))}
    paths = {}
    metadata = {}
    aliases = {}
    compat = {}
    for row in c.execute("SELECT * FROM assets"):
        aid = str(row["asset_id"])
        path = store.managed_asset_path(row)
        if path is not None:
            aliases.setdefault(pathnorm.normalize_abs_path(path.resolve()), set()).add(aid)
        if row["source"] == "upsert_file" and aid in ids and aid not in shared:
            compat[aid] = (row["sha256"], row["size"])
        candidates = []
        if row["storage_rel"]:
            candidates.append(store.root / Path(row["storage_rel"]))
        if row["origin_path"]:
            candidates.extend((Path(row["origin_path"]), cfg.map_path(row["origin_path"])))
        for candidate in candidates:
            if candidate.is_absolute():
                aliases.setdefault(pathnorm.normalize_abs_path(candidate.resolve()), set()).add(aid)
        if aid not in ids or aid in shared or path is None or not _io_path(path).is_file():
            continue
        if path.is_symlink():
            continue
        if _file_meta(path) == (row["sha256"], row["size"]):
            paths[aid] = path
            metadata[aid] = (row["sha256"], row["size"])
    grouped = {}
    for aid, path in list(paths.items()):
        others = aliases[pathnorm.normalize_abs_path(path.resolve())] - {aid}
        if any(other not in compat or compat[other] != metadata[aid] for other in others):
            del paths[aid]
        else:
            grouped[aid] = (aid, *sorted(others))
    edges = c.execute("SELECT parent_asset_id, child_asset_id FROM asset_components").fetchall()
    while True:
        blocked = {child for parent, child in edges if child in paths and parent not in paths}
        if not blocked:
            break
        for child in blocked:
            del paths[child]
    for aid, src in sorted(paths.items()):
        _stage_delete(src, trash / src.relative_to(store.root), grouped[aid], metadata[aid], staged)
    return sorted(ids - {aid for _, _, group in staged for aid in group})


def _stage_delete(src, dst, group, expected, staged):
    from ..asset_store import _file_meta, _io_path

    _io_path(dst.parent).mkdir(parents=True, exist_ok=True)
    _io_path(src).rename(_io_path(dst))
    staged.append((src, dst, group))
    if _file_meta(dst) != expected:
        raise OSError(f"file changed during managed deletion: {src}")


def _stage_v1_managed(cfg, db, paper_id, staged, trash, root):
    from .. import managed_v2, pathnorm
    from ..asset_store import _file_meta, _io_path

    for kind, candidate, managed_root in (
        ("pdf", managed_v2._managed_pdf_path, managed_v2.library_root(cfg)),
        ("md", managed_v2._managed_md_path, managed_v2.mineru_root(cfg)),
    ):
        row = db.get_file(paper_id, kind)
        if not row:
            continue
        path = candidate(cfg, db, paper_id)
        if path is None or not _io_path(path).is_file() or path.is_symlink():
            continue
        pathnorm.ensure_within(root, path)
        pathnorm.ensure_within(managed_root, path)
        key = pathnorm.normalize_abs_path(path.resolve())
        if any(other["managed_name"] == path.name or
               pathnorm.normalize_abs_path(other["path"]) == key
               for other in db._conn.execute(
                   "SELECT managed_name, path FROM files WHERE kind=? AND paper_id<>?",
                   (kind, paper_id))):
            continue
        expected = (row["sha256"], row["size"])
        if _file_meta(path) != expected:
            continue
        if (pathnorm.normalize_abs_path(row["path"]) == key
                and not row["managed_name"] and not row["managed"]):
            continue
        plain = Path(pathnorm.strip_long_prefix(str(path)))
        _stage_delete(path, trash / plain.relative_to(root), (), expected, staged)


def _restore_staged(staged):
    from ..asset_store import _io_path

    errors = []
    for src, dst, _ in reversed(staged):
        try:
            if _io_path(src).exists():
                raise FileExistsError(src)
            _io_path(dst).rename(_io_path(src))
        except OSError as exc:
            errors.append(f"{dst}: {exc}")
    return errors


def _discard_staged(staged):
    from ..asset_store import _io_path

    errors = []
    for _, dst, _ in staged:
        try:
            _io_path(dst).unlink()
        except OSError as exc:
            errors.append(f"{dst}: {exc}")
    return errors


def _remove_empty_staging_dirs(trash, staged):
    from ..asset_store import _io_path

    dirs = {parent for _, dst, _ in staged for parent in dst.parents
            if parent == trash or trash in parent.parents}
    for directory in sorted(dirs, key=lambda path: len(path.parts), reverse=True):
        try:
            _io_path(directory).rmdir()
        except OSError:
            pass


def paper_or_404(db: Database, paper_id: int) -> dict:
    row = db.paper_row(paper_id)
    if not row:
        raise PaperNotFound(paper_id)
    return row


def stats(db: Database) -> dict:
    return db.stats()


def search(db: Database, *, query: str = "", year: int | None = None,
           has_pdf: bool | None = None, has_md: bool | None = None,
           tag: str = "", sort: str = "updated_desc", mode: str = "word",
           group_id: int | None = None, kind: str | None = None) -> list[dict]:
    rows = db.list_papers(query=query, year=year, has_pdf=has_pdf,
                          has_md=has_md, tag=tag, sort=sort, mode=mode,
                          kind=kind)
    if group_id is not None:
        ids = set(db.group_paper_ids(group_id))
        rows = [r for r in rows if r["id"] in ids]
    return rows


def _editable_snapshot(db, paper_id):
    import hashlib
    row = paper_or_404(db, paper_id)
    row["authors"] = [a[0] for a in db._conn.execute(
        "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
        "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))]
    if isinstance(row.get("keywords"), str):
        try:
            row["keywords"] = json.loads(row["keywords"])
        except ValueError:
            row["keywords"] = []
    data = {key: row.get(key) for key in EDITABLE}
    data["provenance"] = db.provenance(paper_id)
    revision = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    return row, revision


def get_paper(cfg, db: Database, paper_id: int) -> dict:
    """Full detail row: metadata + authors + tags + files (asset shape when v2)."""
    with db._lock:
        row = paper_or_404(db, paper_id)
        row["authors"] = [r["name"] for r in db._conn.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))]
        row["tags"] = [r["name"] for r in db._conn.execute(
            "SELECT t.name FROM paper_tags pt JOIN tags t ON t.id=pt.tag_id "
            "WHERE pt.paper_id=? ORDER BY t.name", (paper_id,))]
        if db.is_v2:
            from ..asset_store import AssetStore
            files = AssetStore(cfg, db).paper_files(paper_id)
            row["files"] = [{
                "id": f["id"], "kind": f["kind"], "rel_path": f["rel_path"],
                "path": f["path"], "size": f["size"], "sha256": f["sha256"],
                "status": f["status"], "managed": f["managed"],
                "created_at": f["created_at"], "managed_name": f["managed_name"],
                "asset_id": f.get("asset_id"),
                "link_id": f.get("link_id"),
                "legacy_file_id": f.get("legacy_file_id"),
                "role": f.get("role"),
                "search_enabled": bool(f.get("search_enabled")),
            } for f in files]
        else:
            row["files"] = [dict(r) for r in db._conn.execute(
                "SELECT id, kind, rel_path, path, size, sha256, status, managed "
                "FROM files WHERE paper_id=? ORDER BY kind, rel_path", (paper_id,))]
        row["provenance"] = db.provenance(paper_id)
        row["revision"] = _editable_snapshot(db, paper_id)[1]
        if isinstance(row.get("keywords"), str):
            try:
                row["keywords"] = json.loads(row["keywords"])
            except json.JSONDecodeError:
                row["keywords"] = []
        return row


def edit_paper(db: Database, paper_id: int, body: dict[str, Any], *,
               source: str = "manual", confidence: float = 1.0) -> dict:
    """Check and edit under one write lock, including the metadata index."""
    with db._immediate_tx() as c:
        row, revision = _editable_snapshot(db, paper_id)
        expected = body.get("expected_revision", body.get("_expected_revision"))
        if expected is not None and expected != revision:
            raise PaperConflict(paper_id, str(expected), revision)
        changed = {}
        for field, value in body.items():
            if field not in EDITABLE:
                continue
            if field == "year":
                value = int(value) if str(value).strip().isdigit() else None
            if field == "keywords" and isinstance(value, str):
                value = [k.strip() for k in value.split(",") if k.strip()]
            old = row.get(field)
            if source == "manual" and (old == value or
                    (old in (None, "", []) and value in (None, "", []))):
                continue
            if db._set_field_in_tx(c, paper_id, field, value, source, float(confidence)):
                changed[field] = value
        if changed:
            db.reindex_fts(paper_id)
            revision = _editable_snapshot(db, paper_id)[1]
        return {"changed": changed, "source": source,
                "confidence": float(confidence), "revision": revision}


def add_tag(db: Database, paper_id: int, name: str) -> None:
    paper_or_404(db, paper_id)
    db.add_tag(paper_id, name)


def remove_tag(db: Database, paper_id: int, name: str) -> None:
    paper_or_404(db, paper_id)
    db.remove_tag(paper_id, name)


def delete_paper(cfg, db: Database, paper_id: int,
                 delete_managed: bool = False) -> dict:
    """Delete a paper with staged managed-file cleanup."""
    import uuid
    from .. import pathnorm

    staged = []
    purged = None
    root = Path(cfg.root).resolve()
    trash = root / "data" / ".trash" / ("delete-" + uuid.uuid4().hex)
    detail = f"paper_id={paper_id}; delete_managed={delete_managed}"
    try:
        with db.tx() as c:
            paper_or_404(db, paper_id)
            if delete_managed:
                pathnorm.ensure_within(root, trash)
            if delete_managed and db.is_v2:
                protected = _stage_v2_managed(cfg, db, paper_id, staged, trash)
                purged = {"paper_id": paper_id, "files_removed": len(staged),
                          "assets_staged": [aid for _, _, group in staged for aid in group],
                          "assets_protected": protected}
                from .. import indexing
                for _, _, group in staged:
                    for aid in group:
                        indexing.validate_asset_in_tx(db, c, aid, cfg=cfg, root=cfg.root)
            elif delete_managed:
                _stage_v1_managed(cfg, db, paper_id, staged, trash, root)
                purged = {"paper_id": paper_id, "files_removed": len(staged)}
            detail += f"; purged={purged['files_removed'] if purged else 0}"
            db._create_job_in_tx(c, "remove_paper", paper_id, "done", detail)
            c.execute("DELETE FROM paper_authors WHERE paper_id=?", (paper_id,))
            c.execute("DELETE FROM papers WHERE id=?", (paper_id,))
            c.execute("DELETE FROM papers_fts WHERE papers_id=?", (paper_id,))
            c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (paper_id,))
    except PaperNotFound:
        raise
    except BaseException as exc:
        errors = _restore_staged(staged)
        _remove_empty_staging_dirs(trash, staged)
        failure = f"{detail}; {type(exc).__name__}: {exc}"
        if errors:
            failure += "; rollback: " + "; ".join(errors)
        try:
            db.create_job("remove_paper", None, "error", failure)
        except Exception as audit_error:
            failure += f"; audit: {audit_error}"
            raise RuntimeError(failure) from exc
        if errors:
            raise RuntimeError(failure) from exc
        raise
    errors = _discard_staged(staged)
    _remove_empty_staging_dirs(trash, staged)
    if errors:
        db.create_job("remove_paper", None, "error", detail + "; cleanup: " + "; ".join(errors))
        purged["cleanup_errors"] = errors
    return {"ok": True, "delete_managed": delete_managed, "purged": purged,
            "note": "数据库记录已移除。"}


def cite_paper(db: Database, paper_id: int, fmt: str = "bibtex") -> dict:
    row = paper_or_404(db, paper_id)
    text = cite.to_bibtex(row) if fmt == "bibtex" else cite.to_gbt7714(row)
    return {"paper_id": paper_id, "format": fmt, "text": text}


def export_citations(db: Database, ids: list[int], fmt: str = "bibtex") -> str:
    chunks = []
    for pid in ids[:500]:
        row = db.paper_row(pid)
        if not row:
            continue
        row["authors"] = [r["name"] for r in db._conn.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (pid,))]
        chunks.append(cite.to_bibtex(row) if fmt == "bibtex"
                      else cite.to_gbt7714(row))
    return ("\n\n".join(chunks) + "\n") if chunks else ""


def similar(db: Database, paper_id: int, top: int = 5) -> dict:
    paper_or_404(db, paper_id)
    items = db.similar_papers(paper_id, top=top)
    return {"paper_id": paper_id, "count": len(items), "items": items,
            "method": "token-Jaccard(title 0.5/abstract 0.3/keywords 0.2)"
                      "+0.1 same-journal, CJK bigrams;无外部模型依赖"}


def resolve_file(cfg, db: Database, paper_id: int, kind: str):
    return assets_service.resolve_file(cfg, db, paper_id, kind)
