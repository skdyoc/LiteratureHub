"""Backup / verify / restore / repair and read-only library verification (2.0-a.2).

Nothing in this module imports ``lithub.main`` (which opens the real database
at import time) or calls ``Config.load()`` implicitly.  Every public operation
defaults to ``allow_real_data=False`` and refuses the real library database
before creating any directory or file.

Safety rules:

* backups use SQLite's Online Backup API into a brand-new timestamped
  directory, write a manifest (product/DB/config versions, hashes, counts,
  digests, integrity, asset inventory) and a report with the final manifest
  SHA-256; source files are never modified;
* verification is strictly read-only (URI read-only / private sidecar copy)
  and checks integrity, foreign keys, all assets (including images and
  superseded history), sizes/hashes, orphan references, legacy view mapping,
  FTS reconciliation and index-state consistency;
* restore verifies the backup first, creates a new pre-restore backup of the
  current target, saves old sidecars, restores DB + managed assets, and
  verifies again; external originals are never touched;
* repair only rebuilds derived state (FTS, asset_index_state,
  paper_index_status, file-derived statuses) from sha-verified assets; it
  never deletes an asset or source file and never edits user metadata.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import __version__, indexing, pathnorm
from .config import CONFIG_SCHEMA_VERSION
from .migrations import schema as v2schema
from .migrations import v1_to_v2 as mig

MANIFEST_VERSION = 2
BACKUP_KIND = "literaturehub-backup"
PARENT_ROOT_NAMES = ("library", "mineru")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _write_json(path: Path, obj: Any) -> None:
    mig._atomic_write_json(Path(path), obj)


def _file_sha(path: Path | str) -> str:
    return mig._sha256_file(path)


def _file_size(path: Path | str) -> int:
    st = mig._file_stat(path)
    return int(st.st_size) if st is not None else -1


def _exists(path: Path | str) -> bool:
    return mig._file_exists(path)


def _mkdirs_long(path: Path) -> None:
    p = Path(path)
    missing = []
    cur = p
    while not _exists(cur) and len(str(cur)) > len(str(cur.anchor)):
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for m in reversed(missing):
        mig._io_path(m).mkdir(exist_ok=True)


def _copy_file(src: Path | str, dst: Path | str) -> None:
    _mkdirs_long(Path(dst).parent)
    shutil.copyfile(str(mig._io_path(src)), str(mig._io_path(dst)))


def _rel_under_root(path: Path | str, root: Path | str) -> str | None:
    s = pathnorm.strip_long_prefix(str(path)).replace("\\", "/")
    r = pathnorm.strip_long_prefix(str(root)).replace("\\", "/").rstrip("/")
    if not r:
        return None
    if s[:len(r)].casefold() == r.casefold() and s[len(r):].startswith("/"):
        return s[len(r) + 1:]
    return None


def _is_managed_rel(rel: str) -> bool:
    r = rel.replace("\\", "/").lstrip("/").casefold()
    return r.startswith("data/library/") or r.startswith("data/mineru/")


def _path_within(child: Path | str, parent: Path | str) -> bool:
    c = pathnorm.normalize_abs_path(child)
    p = pathnorm.normalize_abs_path(parent)
    return bool(c) and bool(p) and (c == p or c.startswith(p + "/"))


def _protected_real(path: Path | str) -> bool:
    return mig._is_real_library(Path(path))


def _refused(op: str, path: Path | str) -> dict[str, Any]:
    return {"ok": False, "status": "refused",
            "errors": [{"code": "REAL_LIBRARY_REFUSED",
                        "message": f"refusing to {op} the real library database "
                                   f"{path} without allow_real_data=True "
                                   f"(manual step only)"}],
            "warnings": [], "db_path": str(path)}


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    d: dict[str, Any] = {"code": code, "message": message}
    d.update(extra)
    return d


def _digests(conn: sqlite3.Connection) -> dict[str, str]:
    def has_table(name: str) -> bool:
        try:
            return bool(conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,)).fetchone())
        except sqlite3.DatabaseError:
            return False

    out: dict[str, str] = {
        "papers": "", "files": "", "assets": "", "paper_assets": "",
        "asset_origins": "", "asset_components": "", "asset_operations": "",
        "paper_tags": "",
    }
    try:
        out["papers"] = mig._papers_digest(conn)
    except Exception:
        pass
    try:
        if has_table("files_legacy"):
            out["files"] = mig._rows_digest(
                conn, "files_legacy", v2schema.LEGACY_FILE_COLUMNS)
        elif has_table("files"):
            out["files"] = mig._legacy_files_digest(conn)
    except Exception:
        pass
    tables = {
        "assets": ("assets", ("asset_id", "sha256", "kind", "size",
                              "storage_rel", "origin_path", "source", "status",
                              "created_at", "updated_at", "mtime"), "asset_id"),
        "paper_assets": ("paper_assets", ("link_id", "legacy_file_id",
                                          "paper_id", "asset_id", "role",
                                          "search_enabled", "status", "rel_path",
                                          "created_at"), "link_id"),
        "asset_origins": ("asset_origins", ("origin_id", "asset_id",
                                            "origin_kind", "path_raw",
                                            "path_norm", "is_primary", "active",
                                            "created_at"), "origin_id"),
        "asset_components": ("asset_components", ("parent_asset_id",
                                                  "child_asset_id", "relation",
                                                  "ordinal", "relative_path",
                                                  "path_key", "created_at"),
                             "parent_asset_id, relation, relative_path"),
        "asset_operations": ("asset_operations", ("id", "caller_id",
                                                  "operation_type",
                                                  "idempotency_key",
                                                  "fingerprint", "asset_id",
                                                  "link_id", "status",
                                                  "result_json", "created_at"),
                             "id"),
        "paper_tags": ("paper_tags", ("paper_id", "tag_id", "source",
                                      "source_ref"), "paper_id, tag_id"),
    }
    for key, (table, cols, order) in tables.items():
        if not has_table(table):
            continue
        try:
            existing = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            if all(c in existing for c in cols):
                out[key] = mig._rows_digest(conn, table, cols, order_by=order)
        except Exception:
            pass
    return out


def _canonical_line(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _asset_candidates(asset: dict, root: Path, cfg=None) -> list[Path]:
    cands: list[Path] = []
    sr = asset.get("storage_rel")
    if sr:
        p = Path(str(sr))
        if not p.is_absolute():
            p = root / str(sr)
        cands.append(p)
    op = asset.get("origin_path")
    if op:
        cands.append(Path(str(op)))
        if cfg is not None:
            try:
                cands.append(cfg.map_path(str(op)))
            except Exception:
                pass
    return cands


def _resolve_existing_asset(asset: dict, root: Path,
                            cfg=None) -> tuple[Path | None, list[Path]]:
    cands = _asset_candidates(asset, root, cfg)
    for p in cands:
        if _exists(p):
            return p, cands
    return None, cands


# --------------------------------------------------------------- backup

def _new_backup_id() -> str:
    return ("bk-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
            + "-" + uuid.uuid4().hex[:8])


def _inventory_write(path: Path, entries: list[dict]) -> str:
    data = "".join(_canonical_line(e) + "\n" for e in entries).encode("utf-8")
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return _sha256_bytes(data)


def _v2_inventory(conn: sqlite3.Connection, root: Path, cfg, backup_dir: Path,
                  include_assets: bool,
                  warnings: list[str]) -> tuple[list[dict], dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM assets ORDER BY asset_id").fetchall()
    entries: list[dict] = []
    missing: list[str] = []
    by_kind: dict[str, int] = {}
    copied_map: dict[str, dict] = {}
    copied_entries = 0
    external = 0
    for r in rows:
        asset = dict(r)
        aid = str(asset["asset_id"])
        kind = str(asset["kind"])
        by_kind[kind] = by_kind.get(kind, 0) + 1
        path, cands = _resolve_existing_asset(asset, root, cfg)
        disk_exists = path is not None
        expected_sha = str(asset["sha256"])
        expected_size = int(asset["size"])
        actual_sha = None
        actual_size = None
        matches_db = None
        if disk_exists:
            try:
                actual_sha = _file_sha(path)
                actual_size = _file_size(path)
                matches_db = (actual_sha == expected_sha and
                              actual_size == expected_size)
            except OSError as e:
                warnings.append(f"asset {aid}: unreadable file {path}: {e}")
                disk_exists = False
                path = None
        if not disk_exists:
            missing.append(aid)
        managed_rel = None
        if path is not None:
            rel = _rel_under_root(path, root)
            if rel and _is_managed_rel(rel):
                managed_rel = rel
        if managed_rel is None and cands:
            # A missing managed asset still records where it was expected to live.
            rel = _rel_under_root(cands[0], root)
            if rel and _is_managed_rel(rel):
                managed_rel = rel
        managed = managed_rel is not None
        backup_rel = None
        copied = False
        if managed and disk_exists and include_assets:
            backup_rel = managed_rel.replace("\\", "/")
            dst = backup_dir / backup_rel
            pathnorm.ensure_within(backup_dir, dst)
            if backup_rel in copied_map:
                first = copied_map[backup_rel]
                actual_sha = first["actual_sha256"]
                actual_size = first["actual_size"]
                copied = True
            else:
                _copy_file(path, dst)
                csha = _file_sha(dst)
                csize = _file_size(dst)
                if csha != actual_sha or csize != actual_size:
                    raise RuntimeError(
                        f"backup copy verification failed for {backup_rel}")
                copied_map[backup_rel] = {"actual_sha256": actual_sha,
                                          "actual_size": actual_size}
                copied = True
            copied_entries += 1
        elif not managed:
            external += 1
        if disk_exists and matches_db is False:
            warnings.append(
                f"asset {aid}: disk bytes differ from DB sha/size "
                f"(db={expected_sha[:12]}/{expected_size}, "
                f"disk={str(actual_sha)[:12]}/{actual_size})")
        entries.append({
            "record_type": "asset", "asset_id": aid,
            "legacy_file_id": None, "kind": kind,
            "sha256": expected_sha, "size": expected_size,
            "status": asset["status"], "storage_rel": asset["storage_rel"],
            "origin_path": asset["origin_path"], "rel_path": None,
            "managed": managed, "disk_exists": bool(disk_exists),
            "managed_rel": managed_rel, "backup_rel": backup_rel,
            "copied": bool(copied), "actual_sha256": actual_sha,
            "actual_size": actual_size, "matches_db": matches_db,
        })
    total_bytes = sum(int(v["actual_size"] or 0)
                      for v in copied_map.values())
    summary = {
        "included": bool(include_assets), "record_type": "v2_assets",
        "inventory_file": "assets-manifest.jsonl",
        "inventory_sha256": "", "entries": len(entries),
        "copied": copied_entries, "total_bytes": total_bytes,
        "by_kind": by_kind, "missing_on_disk": sorted(missing),
        "missing_on_disk_count": len(missing),
        "external_not_copied": external,
    }
    return entries, summary


def _v1_inventory(conn: sqlite3.Connection, root: Path,
                  backup_dir: Path, include_assets: bool,
                  warnings: list[str]) -> tuple[list[dict], dict[str, Any]]:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
    rows = conn.execute("SELECT * FROM files ORDER BY id").fetchall()
    entries: list[dict] = []
    missing: list[str] = []
    by_kind: dict[str, int] = {}
    copied_map: dict[str, dict] = {}
    copied_entries = 0
    external = 0
    for r in rows:
        row = dict(r)
        lid = int(row["id"])
        kind = str(row["kind"])
        by_kind[kind] = by_kind.get(kind, 0) + 1
        expected_sha = str(row["sha256"])
        expected_size = int(row["size"])
        candidates: list[Path] = []
        raw = str(row.get("path") or "")
        if raw:
            candidates.append(Path(raw))
        mn = row.get("managed_name") if "managed_name" in cols else None
        if mn:
            name = Path(str(mn)).name
            if kind == "pdf":
                candidates.insert(0, root / "data" / "library" / name)
            elif kind == "md":
                candidates.insert(0, root / "data" / "mineru" / name)
            else:
                candidates.insert(0, root / "data" / "library" / name)
                candidates.insert(1, root / "data" / "mineru" / name)
        path = next((p for p in candidates if _exists(p)), None)
        disk_exists = path is not None
        actual_sha = actual_size = None
        matches_db = None
        if disk_exists:
            try:
                actual_sha = _file_sha(path)
                actual_size = _file_size(path)
                matches_db = (actual_sha == expected_sha and
                              actual_size == expected_size)
            except OSError as e:
                warnings.append(f"legacy file {lid}: unreadable {path}: {e}")
                disk_exists = False
                path = None
        if not disk_exists:
            missing.append(lid)
        managed_rel = None
        src_for_rel = path if path is not None else (candidates[0] if candidates else None)
        if src_for_rel is not None:
            rel = _rel_under_root(src_for_rel, root)
            if rel and _is_managed_rel(rel):
                managed_rel = rel
        managed = managed_rel is not None
        backup_rel = None
        copied = False
        if managed and disk_exists and include_assets:
            backup_rel = managed_rel.replace("\\", "/")
            dst = backup_dir / backup_rel
            pathnorm.ensure_within(backup_dir, dst)
            if backup_rel in copied_map:
                first = copied_map[backup_rel]
                actual_sha = first["actual_sha256"]
                actual_size = first["actual_size"]
                copied = True
            else:
                _copy_file(path, dst)
                csha = _file_sha(dst)
                csize = _file_size(dst)
                if csha != actual_sha or csize != actual_size:
                    raise RuntimeError(
                        f"backup copy verification failed for {backup_rel}")
                copied_map[backup_rel] = {"actual_sha256": actual_sha,
                                          "actual_size": actual_size}
                copied = True
            copied_entries += 1
        elif not managed:
            external += 1
        if disk_exists and matches_db is False:
            warnings.append(
                f"legacy file {lid}: disk bytes differ from DB sha/size")
        entries.append({
            "record_type": "legacy_file", "asset_id": None,
            "legacy_file_id": lid, "kind": kind,
            "sha256": expected_sha, "size": expected_size,
            "status": row.get("status", "indexed"),
            "storage_rel": None, "origin_path": raw,
            "rel_path": row.get("rel_path", ""),
            "managed": managed, "disk_exists": bool(disk_exists),
            "managed_rel": managed_rel, "backup_rel": backup_rel,
            "copied": bool(copied), "actual_sha256": actual_sha,
            "actual_size": actual_size, "matches_db": matches_db,
        })
    total_bytes = sum(int(v["actual_size"] or 0)
                      for v in copied_map.values())
    summary = {
        "included": bool(include_assets), "record_type": "v1_legacy_files",
        "inventory_file": "assets-manifest.jsonl",
        "inventory_sha256": "", "entries": len(entries),
        "copied": copied_entries, "total_bytes": total_bytes,
        "by_kind": by_kind, "missing_on_disk": sorted(missing),
        "missing_on_disk_count": len(missing),
        "external_not_copied": external,
    }
    return entries, summary


def create_backup(db_path: Path | str, *, root: Path | str | None = None,
                  backup_dir: Path | str | None = None, label: str = "manual",
                  include_assets: bool = True,
                  allow_real_data: bool = False, cfg=None) -> dict[str, Any]:
    """Create a verified SQLite backup + manifest (+ managed assets)."""
    db_path = Path(db_path)
    if _protected_real(db_path) and not allow_real_data:
        return _refused("back up", db_path)
    if not db_path.is_file():
        return {"ok": False, "status": "failed",
                "errors": [_error("DB_NOT_FOUND",
                                  f"database not found: {db_path}")],
                "warnings": []}
    root_p = (Path(root) if root is not None
              else mig._infer_root(db_path)).resolve()
    backups_parent = (Path(backup_dir) if backup_dir is not None
                      else root_p / "data" / "backups")
    if mig._inside_existing_backup_dir(backups_parent):
        return {"ok": False, "status": "refused",
                "errors": [_error(
                    "BACKUP_DIR_READ_ONLY",
                    "refusing to write inside an existing backup directory; "
                    "pass its parent as backup_dir")],
                "warnings": []}
    backup_id = _new_backup_id()
    target = backups_parent / backup_id
    report: dict[str, Any] = {
        "ok": False, "status": "failed", "backup_id": backup_id,
        "label": label, "created_at": _now(), "db_path": str(db_path),
        "root": str(root_p), "backup_dir": str(target), "errors": [],
        "warnings": [],
    }
    manifest: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION, "kind": BACKUP_KIND,
        "backup_id": backup_id, "label": label,
        "created_at": report["created_at"], "status": "in_progress",
        "tool": "lithub.maintenance", "tool_version": __version__,
        "product_version": __version__,
        "config_schema_version": CONFIG_SCHEMA_VERSION,
        "sqlite_version": sqlite3.sqlite_version,
        "python_version": sys.version.split()[0],
        "source_db": str(db_path), "root": str(root_p),
        "errors": [], "warnings": [],
    }
    manifest_path = target / "manifest.json"
    report_path = target / "report.json"
    manifest["report_path"] = str(report_path)
    report["manifest_path"] = str(manifest_path)
    report["report_path"] = str(report_path)

    def _finish(status: str, errors: list[dict], warnings: list[str]) -> dict:
        report["status"] = status
        report["ok"] = status == "completed"
        report["errors"] = errors
        report["warnings"] = warnings
        report["finished_at"] = _now()
        manifest["status"] = status
        manifest["errors"] = errors
        manifest["warnings"] = warnings
        manifest["finished_at"] = report["finished_at"]
        try:
            _write_json(manifest_path, manifest)
            report["manifest_sha256"] = _file_sha(manifest_path)
            report["backup_sha256"] = manifest.get("backup_sha256")
            _write_json(report_path, report)
        except OSError:
            pass
        return report

    try:
        target.mkdir(parents=True, exist_ok=False)
    except OSError as e:
        return {"ok": False, "status": "failed",
                "errors": [_error("BACKUP_DIR_CREATE_FAILED", str(e))],
                "warnings": []}
    backup_path = target / "database.db"
    try:
        _write_json(manifest_path, manifest)  # in_progress marker first
        source_sidecars = {}
        for suffix in ("-wal", "-shm", "-journal"):
            sp = Path(str(db_path) + suffix)
            if _exists(sp):
                source_sidecars[suffix] = _file_size(sp)
        source_sha = _file_sha(db_path)
        source_size = _file_size(db_path)
        source_mtime_ns = db_path.stat().st_mtime_ns
        mig._backup_sqlite(db_path, backup_path)
        backup_sha = _file_sha(backup_path)
        backup_size = _file_size(backup_path)
        with mig._open_precheck(backup_path) as conn:
            counts = mig._table_counts(conn)
            digests = _digests(conn)
            schema_version = mig._schema_version(conn)
            integrity_lines = mig._integrity_lines(conn)
            fatal, int_warn = mig._split_integrity(integrity_lines)
            fks = mig._fk_errors(conn)
        if fatal:
            return _finish("failed", [_error(
                "BACKUP_INTEGRITY_FAILED",
                "integrity_check fatal: " + "; ".join(fatal[:5]))], [])
        if fks:
            return _finish("failed", [_error(
                "BACKUP_FK_FAILED",
                "foreign_key_check failed: " + "; ".join(fks[:5]))], [])
        warnings = [f"integrity warning: {w}" for w in int_warn]
        manifest.update({
            "created_at": report["created_at"],
            "source_db_sha256": source_sha,
            "source_db_size": source_size,
            "source_db_mtime_ns": source_mtime_ns,
            "source_db_schema_version": schema_version,
            "source_db_journal_mode": "wal" if "-wal" in source_sidecars else "delete",
            "source_sidecars": source_sidecars,
            "backup_file": "database.db",
            "backup_path": str(backup_path),
            "backup_sha256": backup_sha,
            "backup_size": backup_size,
            "backup_schema_version": schema_version,
            "db_schema_version": schema_version,
            "schema_version_before": schema_version,
            "schema_version_after": schema_version,
            "sqlite_version": sqlite3.sqlite_version,
            "python_version": sys.version.split()[0],
            "counts": counts,
            "tables": counts,
            "papers": counts.get("papers"),
            "files": counts.get("files", counts.get("files_legacy")),
            "digests": digests,
            "papers_rows_sha256": digests.get("papers", ""),
            "legacy_files_rows_sha256": digests.get("files", ""),
            "assets_rows_sha256": digests.get("assets", ""),
            "paper_assets_rows_sha256": digests.get("paper_assets", ""),
            "asset_origins_rows_sha256": digests.get("asset_origins", ""),
            "asset_components_rows_sha256": digests.get("asset_components", ""),
            "integrity": {
                "integrity_check": integrity_lines,
                "fatal": fatal,
                "warnings": int_warn,
                "foreign_key_check": fks,
            },
            "warnings": warnings,
            "errors": [],
        })
        # Manifest is on disk before the asset copy step begins.
        _write_json(manifest_path, manifest)

        # ---- asset inventory / copies -------------------------------------
        with mig._open_precheck(backup_path) as conn:
            if schema_version >= 2:
                entries, asset_summary = _v2_inventory(
                    conn, root_p, cfg, target, include_assets, warnings)
            else:
                entries, asset_summary = _v1_inventory(
                    conn, root_p, target, include_assets, warnings)
        inv_path = target / "assets-manifest.jsonl"
        inv_sha = _inventory_write(inv_path, entries)
        asset_summary["inventory_sha256"] = inv_sha
        manifest["assets"] = asset_summary
        manifest["warnings"] = warnings
        report["label"] = label
        report["counts"] = counts
        report["digests"] = digests
        report["integrity"] = manifest["integrity"]
        report["assets"] = asset_summary
        report["backup_path"] = str(backup_path)
        report["backup_sha256"] = backup_sha
        report["backup_size"] = backup_size
        report["schema_version"] = schema_version
        report["product_version"] = __version__
        report["config_schema_version"] = CONFIG_SCHEMA_VERSION
        return _finish("completed", [], warnings)
    except Exception as e:
        msg = f"{type(e).__name__}: {e}"
        return _finish("failed", [_error("BACKUP_FAILED", msg)],
                       list(manifest.get("warnings") or []))


# --------------------------------------------------------------- verify backup

def _load_inventory(backup_dir: Path, manifest: dict, *,
                    v2_required: bool = False) -> tuple[list[dict], list[dict]]:
    errors: list[dict] = []
    assets = manifest.get("assets")
    if not isinstance(assets, dict):
        if v2_required:
            errors.append(_error(
                "MANIFEST_FIELD_MISSING",
                "manifest.assets must be an object", field="assets"))
        return [], errors
    inv_file = assets.get("inventory_file")
    if not isinstance(inv_file, str) or not inv_file.strip():
        if v2_required:
            errors.append(_error(
                "INVENTORY_FIELD_MISSING",
                "manifest.assets.inventory_file is required",
                field="assets.inventory_file"))
        return [], errors
    inv_path = Path(backup_dir) / str(inv_file)
    try:
        pathnorm.ensure_within(backup_dir, inv_path)
    except pathnorm.PathValidationError as e:
        errors.append(_error(
            "INVENTORY_PATH_UNSAFE",
            f"inventory_file escapes the backup directory: {inv_file!r} ({e})",
            path=str(inv_file)))
        return [], errors
    if not _exists(inv_path):
        errors.append(_error("INVENTORY_MISSING",
                             f"asset inventory missing: {inv_path}"))
        return [], errors
    expected_sha = assets.get("inventory_sha256")
    if v2_required and (not isinstance(expected_sha, str) or not expected_sha):
        errors.append(_error(
            "MANIFEST_FIELD_MISSING",
            "manifest.assets.inventory_sha256 is required",
            field="assets.inventory_sha256"))
    elif expected_sha:
        actual_sha = _file_sha(inv_path)
        if actual_sha != expected_sha:
            errors.append(_error(
                "INVENTORY_TAMPERED",
                f"asset inventory sha256 mismatch: {actual_sha} != "
                f"{expected_sha}"))
    entries: list[dict] = []
    try:
        for i, line in enumerate(
                Path(inv_path).read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError as e:
                errors.append(_error("INVENTORY_CORRUPT",
                                     f"line {i}: {e}"))
                continue
            if not isinstance(obj, dict):
                errors.append(_error("INVENTORY_CORRUPT",
                                     f"line {i}: not a JSON object"))
                continue
            entries.append(obj)
    except OSError as e:
        errors.append(_error("INVENTORY_UNREADABLE", str(e)))
    if v2_required and (not _is_int(assets.get("entries")) or
                        int(assets["entries"]) < 0):
        errors.append(_error(
            "MANIFEST_FIELD_MISSING",
            "manifest.assets.entries must be a non-negative integer",
            field="assets.entries"))
    elif assets.get("entries") is not None:
        exp_n = assets.get("entries")
        if not _is_int(exp_n) or len(entries) != int(exp_n):
            errors.append(_error(
                "INVENTORY_ENTRY_COUNT_MISMATCH",
                f"inventory entries {len(entries)} != manifest {exp_n!r}"))
    return entries, errors


_V2_REQUIRED_MANIFEST_FIELDS = (
    "product_version",
    "config_schema_version",
    "db_schema_version",
    "backup_sha256",
    "backup_size",
    "counts",
    "digests",
    "papers_rows_sha256",
    "legacy_files_rows_sha256",
    "assets_rows_sha256",
    "paper_assets_rows_sha256",
    "asset_origins_rows_sha256",
    "asset_components_rows_sha256",
)
_V2_REQUIRED_DIGEST_FIELDS = (
    ("papers_rows_sha256", "papers"),
    ("legacy_files_rows_sha256", "files"),
    ("assets_rows_sha256", "assets"),
    ("paper_assets_rows_sha256", "paper_assets"),
    ("asset_origins_rows_sha256", "asset_origins"),
    ("asset_components_rows_sha256", "asset_components"),
)
_V2_DIGEST_KEYS = (
    "papers", "files", "assets", "paper_assets", "asset_origins",
    "asset_components", "asset_operations", "paper_tags",
)


def _manifest_field_valid(field: str, value: Any) -> bool:
    if field == "product_version":
        return isinstance(value, str) and bool(value.strip())
    if field in ("config_schema_version", "db_schema_version"):
        return _is_int(value) and value >= 1
    if field == "backup_sha256":
        return isinstance(value, str) and bool(value)
    if field == "backup_size":
        return _is_int(value) and value >= 0
    if field in ("counts", "digests"):
        return isinstance(value, dict)
    return isinstance(value, str) and bool(value)


def verify_backup(backup_dir: Path | str, *, root: Path | str | None = None,
                  mode: str = "full", check_assets: bool = True,
                  allow_real_data: bool = False,
                  cfg=None) -> dict[str, Any]:
    """Read-only verification of a backup directory + manifest + inventory.

    In addition to manifest/hash/integrity checks, schema-v2 backups are run
    through the same logical verification as a live library (assets on the
    copied tree, legacy view/triggers, FTS reconciliation, index state and
    orphan references) so a logically inconsistent backup can never pass and
    be overwritten by restore.
    """
    backup_dir = Path(backup_dir)
    result: dict[str, Any] = {
        "ok": False, "status": "failed", "checked_at": _now(),
        "backup_dir": str(backup_dir), "errors": [], "warnings": [],
    }
    manifest_path = backup_dir / "manifest.json"
    if not _exists(manifest_path):
        result["errors"].append(_error(
            "MANIFEST_MISSING", f"manifest not found: {manifest_path}"))
        return result
    try:
        manifest = _read_json(manifest_path)
        if not isinstance(manifest, dict):
            raise ValueError("manifest is not an object")
    except Exception as e:
        result["errors"].append(_error("MANIFEST_CORRUPT", str(e)))
        return result
    source_db = manifest.get("source_db")
    if source_db and _protected_real(source_db) and not allow_real_data:
        return {**_refused("verify a backup of", source_db),
                "backup_dir": str(backup_dir)}
    result["manifest_sha256"] = _file_sha(manifest_path)
    result["manifest_version"] = manifest.get("manifest_version")
    result["kind"] = manifest.get("kind")

    def fail(code: str, msg: str, **extra: Any) -> None:
        result["errors"].append(_error(code, msg, **extra))

    def warn(code: str, msg: str, **extra: Any) -> None:
        result["warnings"].append(_error(code, msg, **extra))

    kind = manifest.get("kind")
    mver = manifest.get("manifest_version")
    if mver not in (1, 2) or kind not in (
            BACKUP_KIND, "literaturehub-migration-backup"):
        fail("MANIFEST_UNKNOWN",
             f"unknown manifest version/kind: {mver!r}/{kind!r}")
    backup_format = (mver == 2 or kind == BACKUP_KIND)
    declared_schema = manifest.get("db_schema_version")
    v2_manifest = backup_format and declared_schema != 1
    v1_data_backup = backup_format and declared_schema == 1
    modern_backup = v2_manifest or v1_data_backup
    if manifest.get("status") != "completed":
        fail("BACKUP_INCOMPLETE",
             f"manifest status is {manifest.get('status')!r}, not completed")
    if manifest.get("errors"):
        fail("BACKUP_RECORDED_ERRORS",
             "manifest recorded errors: " + str(manifest.get("errors"))[:300])
    m_warnings = manifest.get("warnings")
    if m_warnings is not None and not isinstance(m_warnings, list):
        fail("MANIFEST_FIELD_INVALID",
             "manifest.warnings must be a list", field="warnings")
    elif isinstance(m_warnings, list):
        for w in m_warnings:
            if isinstance(w, str) and (
                    w.startswith("asset ") or w.startswith("legacy file ")):
                fail("MANIFEST_LOGICAL_WARNING", w)

    # ---- required manifest fields ----------------------------------------
    if modern_backup:
        required_fields = _V2_REQUIRED_MANIFEST_FIELDS if v2_manifest else (
            "product_version", "config_schema_version", "db_schema_version",
            "backup_sha256", "backup_size", "counts", "digests",
            "papers_rows_sha256", "legacy_files_rows_sha256",
        )
        for field in required_fields:
            if field not in manifest:
                fail("MANIFEST_FIELD_MISSING",
                     f"manifest missing required field {field}", field=field)
            elif not _manifest_field_valid(field, manifest[field]):
                fail("MANIFEST_FIELD_INVALID",
                     f"manifest field {field} has an invalid value/type",
                     field=field)
        assets_meta = manifest.get("assets")
        if not isinstance(assets_meta, dict):
            fail("MANIFEST_FIELD_MISSING"
                 if "assets" not in manifest else "MANIFEST_FIELD_INVALID",
                 "manifest.assets must be an object", field="assets")
        else:
            sub_required = (
                ("included", lambda v: isinstance(v, bool), "boolean"),
                ("inventory_file", lambda v: isinstance(v, str) and bool(v.strip()),
                 "non-empty string"),
                ("inventory_sha256", lambda v: isinstance(v, str) and bool(v),
                 "non-empty string"),
                ("entries", lambda v: _is_int(v) and v >= 0, "non-negative int"),
                ("copied", lambda v: _is_int(v) and v >= 0, "non-negative int"),
                ("total_bytes", lambda v: _is_int(v) and v >= 0,
                 "non-negative int"),
                ("by_kind", lambda v: isinstance(v, dict), "object"),
            )
            for field, pred, desc in sub_required:
                if field not in assets_meta:
                    fail("MANIFEST_FIELD_MISSING",
                         f"manifest.assets.{field} is required",
                         field=f"assets.{field}")
                elif not pred(assets_meta[field]):
                    fail("MANIFEST_FIELD_INVALID",
                         f"manifest.assets.{field} must be a {desc}",
                         field=f"assets.{field}")
            if assets_meta.get("included") is not True:
                fail("ASSETS_NOT_INCLUDED",
                     "backup manifest requires assets.included=true",
                     field="assets.included")
    else:
        for field in ("backup_sha256", "backup_size"):
            if field not in manifest or not _manifest_field_valid(
                    field, manifest[field]):
                fail("MANIFEST_FIELD_MISSING",
                     f"manifest missing/invalid required field {field}",
                     field=field)

    # report cross-check
    report_path = backup_dir / "report.json"
    if _exists(report_path):
        try:
            rep = _read_json(report_path)
            msha = result["manifest_sha256"]
            if not isinstance(rep, dict):
                fail("REPORT_CORRUPT", "report.json is not a JSON object")
            else:
                rsha = rep.get("manifest_sha256")
                if not isinstance(rsha, str) or not rsha:
                    fail("REPORT_MANIFEST_MISSING",
                         "report.json manifest_sha256 is missing")
                elif rsha != msha:
                    fail("REPORT_MANIFEST_MISMATCH",
                         "report.json manifest_sha256 does not match manifest.json")
        except Exception as e:
            fail("REPORT_CORRUPT", str(e))
    elif mver == 2:
        fail("REPORT_MISSING", f"report.json missing in {backup_dir}")
    else:
        warn("REPORT_MISSING", "report.json missing")

    backup_file = manifest.get("backup_file")
    if not isinstance(backup_file, str) or not backup_file:
        fail("BACKUP_FILE_MISSING_FIELD", "manifest has no backup_file")
        return result
    if ("/" in backup_file) or ("\\" in backup_file) or \
            Path(backup_file).name != backup_file:
        fail("BACKUP_FILE_PATH_UNSAFE",
             f"backup_file must be a plain name: {backup_file!r}")
        return result
    backup_path = backup_dir / backup_file
    try:
        pathnorm.ensure_within(backup_dir, backup_path)
    except pathnorm.PathValidationError as e:
        fail("BACKUP_FILE_ESCAPES", str(e))
        return result
    if not _exists(backup_path):
        fail("BACKUP_FILE_MISSING", f"backup database missing: {backup_path}")
        return result
    actual_sha = _file_sha(backup_path)
    actual_size = _file_size(backup_path)
    result["backup_sha256"] = actual_sha
    result["backup_size"] = actual_size
    m_backup_sha = manifest.get("backup_sha256")
    if isinstance(m_backup_sha, str) and m_backup_sha:
        if actual_sha != m_backup_sha:
            fail("BACKUP_TAMPERED",
                 f"backup sha256 mismatch: {actual_sha} != {m_backup_sha}")
    elif not v2_manifest:
        fail("MANIFEST_FIELD_MISSING", "backup_sha256 is required",
             field="backup_sha256")
    m_backup_size = manifest.get("backup_size")
    if _is_int(m_backup_size):
        if actual_size != m_backup_size:
            fail("BACKUP_SIZE_MISMATCH",
                 f"backup size {actual_size} != manifest {m_backup_size}")
    elif not v2_manifest:
        fail("MANIFEST_FIELD_MISSING", "backup_size is required",
             field="backup_size")

    # ---- inspect backup DB read-only --------------------------------------
    asset_rows: dict[str, dict] = {}
    legacy_rows: dict[int, dict] = {}
    schema_version = 0
    try:
        with mig._open_precheck(backup_path) as conn:
            integrity = mig._integrity_lines(conn)
            fatal, int_warn = mig._split_integrity(integrity)
            fks = mig._fk_errors(conn)
            counts = mig._table_counts(conn)
            digests = _digests(conn)
            schema_version = mig._schema_version(conn)
            result["schema_version"] = schema_version
            if fatal:
                fail("INTEGRITY_FAILED", "integrity_check fatal: " +
                     "; ".join(fatal[:5]))
            for w in int_warn:
                warn("INTEGRITY_WARNING", w)
            for fk in fks:
                fail("FOREIGN_KEY_FAILED", fk)
            exp_schema = manifest.get("backup_schema_version",
                                      manifest.get("schema_version_before"))
            if exp_schema is not None and (
                    not _is_int(exp_schema) or exp_schema != schema_version):
                fail("SCHEMA_VERSION_MISMATCH",
                     f"backup schema_version {schema_version} != "
                     f"manifest {exp_schema!r}")
            if _is_int(manifest.get("db_schema_version")):
                if manifest["db_schema_version"] != schema_version:
                    fail("SCHEMA_VERSION_MISMATCH",
                         f"db_schema_version {manifest['db_schema_version']} "
                         f"!= backup schema {schema_version}")
            m_counts = manifest.get("counts")
            if m_counts is None:
                m_counts = manifest.get("tables")
            if isinstance(m_counts, dict):
                if v2_manifest:
                    if m_counts != counts:
                        diff = sorted(set(m_counts) | set(counts))
                        bad = [k for k in diff if m_counts.get(k) != counts.get(k)]
                        fail("COUNTS_MISMATCH",
                             "table counts differ: " + ", ".join(bad[:10]))
                else:
                    bad = [k for k, v in m_counts.items()
                           if counts.get(k) != v]
                    if bad:
                        fail("COUNTS_MISMATCH",
                             "table counts differ: " + ", ".join(bad[:10]))
            elif v2_manifest:
                fail("MANIFEST_FIELD_MISSING",
                     "manifest.counts is required", field="counts")
            m_digests = manifest.get("digests")
            if isinstance(m_digests, dict):
                if v2_manifest:
                    for key in _V2_DIGEST_KEYS:
                        if key not in m_digests:
                            fail("DIGEST_MISSING",
                                 f"manifest.digests.{key} is missing",
                                 field=key)
                        elif m_digests[key] != digests.get(key):
                            fail("DIGEST_MISMATCH",
                                 f"{key} rows digest mismatch", field=key)
                else:
                    for key, expected in m_digests.items():
                        if expected and digests.get(key) != expected:
                            fail("DIGEST_MISMATCH",
                                 f"{key} rows digest mismatch", field=key)
            elif v2_manifest:
                fail("MANIFEST_FIELD_MISSING",
                     "manifest.digests is required", field="digests")
            for field, key in _V2_REQUIRED_DIGEST_FIELDS:
                if v2_manifest:
                    val = manifest.get(field)
                    if not isinstance(val, str) or not val:
                        fail("MANIFEST_FIELD_MISSING"
                             if field not in manifest else
                             "MANIFEST_FIELD_INVALID",
                             f"manifest.{field} is required", field=field)
                    elif val != digests.get(key):
                        fail("DIGEST_MISMATCH", f"{field} mismatch",
                             field=key)
            if not v2_manifest:
                if manifest.get("papers_rows_sha256") and \
                        digests.get("papers") != manifest["papers_rows_sha256"]:
                    fail("DIGEST_MISMATCH", "papers_rows_sha256 mismatch",
                         field="papers")
                if manifest.get("legacy_files_rows_sha256") and \
                        digests.get("files") != manifest["legacy_files_rows_sha256"]:
                    fail("DIGEST_MISMATCH",
                         "legacy_files_rows_sha256 mismatch", field="files")
                if manifest.get("assets_rows_sha256") and \
                        digests.get("assets") != manifest["assets_rows_sha256"]:
                    fail("DIGEST_MISMATCH", "assets_rows_sha256 mismatch",
                         field="assets")
            if schema_version == 2:
                frow = conn.execute(
                    "SELECT type FROM sqlite_master WHERE name='files'"
                ).fetchone()
                if not frow or frow[0] != "view":
                    fail("SCHEMA_INVALID", "files is not a read-only view")
                for name in ("files_legacy", "assets", "paper_assets",
                             "asset_index_state", "paper_index_status",
                             "asset_origins", "asset_components"):
                    if not conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE name=? AND "
                            "type='table'", (name,)).fetchone():
                        fail("SCHEMA_INVALID", f"missing table {name}")
                try:
                    for r in conn.execute(
                            "SELECT asset_id, kind, sha256, size, status "
                            "FROM assets"):
                        asset_rows[str(r["asset_id"])] = {
                            "asset_id": str(r["asset_id"]),
                            "kind": r["kind"], "sha256": r["sha256"],
                            "size": int(r["size"]), "status": r["status"],
                        }
                except sqlite3.DatabaseError as e:
                    fail("ASSETS_UNREADABLE", str(e))
            elif schema_version == 1:
                try:
                    for r in conn.execute(
                            "SELECT id, kind, sha256, size, status FROM files"):
                        legacy_rows[int(r["id"])] = {
                            "id": int(r["id"]), "kind": r["kind"],
                            "sha256": r["sha256"], "size": int(r["size"]),
                            "status": r["status"],
                        }
                except sqlite3.DatabaseError as e:
                    fail("LEGACY_FILES_UNREADABLE", str(e))
            result["counts"] = counts
            result["digests"] = digests
    except Exception as e:
        fail("BACKUP_DB_UNREADABLE", f"{type(e).__name__}: {e}")
        return result

    # ---- asset inventory ---------------------------------------------------
    entries, inv_errors = _load_inventory(backup_dir, manifest,
                                          v2_required=modern_backup)
    result["errors"].extend(inv_errors)
    assets_meta = manifest.get("assets")
    assets_included = (isinstance(assets_meta, dict) and
                       assets_meta.get("included") is True)
    result["assets_included"] = assets_included
    result["asset_entries"] = len(entries)
    if isinstance(assets_meta, dict):
        if check_assets and assets_included:
            for e in entries:
                brel = e.get("backup_rel")
                aid = e.get("asset_id") or e.get("legacy_file_id")
                if not brel:
                    if e.get("managed") and e.get("disk_exists"):
                        fail("ASSET_NOT_BACKED_UP",
                             f"managed asset {aid} has no backup_rel",
                             asset_id=aid)
                    continue
                if not isinstance(brel, str):
                    fail("ASSET_PATH_UNSAFE",
                         f"backup_rel must be a string: {brel!r}",
                         asset_id=aid)
                    continue
                src = backup_dir / brel
                try:
                    pathnorm.ensure_within(backup_dir, src)
                except pathnorm.PathValidationError as ex:
                    fail("ASSET_PATH_UNSAFE", str(ex), asset_id=aid)
                    continue
                if not _exists(src):
                    fail("ASSET_BACKUP_MISSING",
                         f"backup asset missing: {brel}", asset_id=aid)
                    continue
                exp_sha = e.get("actual_sha256") or e.get("sha256")
                exp_size = e.get("actual_size")
                if exp_size is None:
                    exp_size = e.get("size")
                if exp_size is not None and _file_size(src) != int(exp_size):
                    fail("ASSET_BACKUP_SIZE_MISMATCH",
                         f"backup asset size mismatch: {brel}", asset_id=aid)
                if mode == "full" and exp_sha and _file_sha(src) != exp_sha:
                    fail("ASSET_BACKUP_TAMPERED",
                         f"backup asset sha256 mismatch: {brel}", asset_id=aid)
        elif check_assets and not assets_included and not modern_backup:
            warn("ASSETS_NOT_INCLUDED",
                 "backup was created with include_assets=False")

    # ---- assets summary consistency with inventory entries ----------------
    if isinstance(assets_meta, dict):
        copied_count = sum(1 for e in entries if e.get("copied") is True)
        if _is_int(assets_meta.get("copied")) and \
                assets_meta["copied"] != copied_count:
            fail("ASSETS_SUMMARY_MISMATCH",
                 f"manifest.assets.copied {assets_meta['copied']} != "
                 f"inventory copied entries {copied_count}",
                 field="assets.copied")
        copied_sizes: dict[str, int] = {}
        for e in entries:
            if e.get("copied") is True:
                brel = e.get("backup_rel")
                sz = e.get("actual_size")
                if sz is None:
                    sz = e.get("size")
                if isinstance(brel, str) and brel and _is_int(sz) and sz >= 0:
                    copied_sizes.setdefault(brel, int(sz))
        expected_total = sum(copied_sizes.values())
        if _is_int(assets_meta.get("total_bytes")) and \
                assets_meta["total_bytes"] != expected_total:
            fail("ASSETS_SUMMARY_MISMATCH",
                 f"manifest.assets.total_bytes {assets_meta['total_bytes']} != "
                 f"inventory copied bytes {expected_total}",
                 field="assets.total_bytes")
        if isinstance(assets_meta.get("by_kind"), dict):
            expected_by_kind: dict[str, int] = {}
            for e in entries:
                k = e.get("kind")
                if isinstance(k, str):
                    expected_by_kind[k] = expected_by_kind.get(k, 0) + 1
            if assets_meta["by_kind"] != expected_by_kind:
                fail("ASSETS_SUMMARY_MISMATCH",
                     f"manifest.assets.by_kind {assets_meta['by_kind']!r} != "
                     f"inventory kinds {expected_by_kind!r}",
                     field="assets.by_kind")

    # ---- inventory coverage + DB/inventory consistency --------------------
    if modern_backup and isinstance(assets_meta, dict):
        if v2_manifest:
            inv_ids: list[str] = []
            for e in entries:
                aid = e.get("asset_id")
                if not isinstance(aid, str) or not aid:
                    fail("INVENTORY_ENTRY_INVALID",
                         "asset inventory entry is missing asset_id")
                    continue
                inv_ids.append(aid)
            seen_ids: set[str] = set()
            dups: list[str] = []
            for aid in inv_ids:
                if aid in seen_ids and aid not in dups:
                    dups.append(aid)
                seen_ids.add(aid)
            if dups:
                fail("INVENTORY_COVERAGE_MISMATCH",
                     f"inventory contains duplicate asset ids: {dups[:10]}")
            if schema_version == 2:
                db_ids = set(asset_rows)
                inv_set = set(seen_ids)
                missing_ids = sorted(db_ids - inv_set)
                extra_ids = sorted(inv_set - db_ids)
                if missing_ids:
                    fail("INVENTORY_COVERAGE_MISMATCH",
                         f"inventory is missing {len(missing_ids)} asset(s)",
                         missing_asset_ids=missing_ids[:20])
                if extra_ids:
                    fail("INVENTORY_COVERAGE_MISMATCH",
                         f"inventory lists {len(extra_ids)} unknown asset(s)",
                         extra_asset_ids=extra_ids[:20])
                for e in entries:
                    aid = e.get("asset_id")
                    row = asset_rows.get(str(aid)) if isinstance(aid, str) else None
                    if not row:
                        continue
                    for field in ("sha256", "size", "kind", "status"):
                        if field not in e:
                            fail("INVENTORY_ENTRY_INVALID",
                                 f"inventory entry for {aid} missing {field}",
                                 asset_id=aid)
                        elif (int(e[field]) if field == "size" and _is_int(e[field])
                              else e[field]) != row[field]:
                            fail("INVENTORY_ASSET_MISMATCH",
                                 f"inventory entry {field} differs from DB for {aid}",
                                 asset_id=aid, field=field)
                    if e.get("matches_db") is False:
                        fail("ASSET_DB_MISMATCH",
                             f"asset {aid} disk bytes differed from the DB row "
                             f"when the backup was taken", asset_id=aid)
        elif v1_data_backup and schema_version == 1:
            legacy_ids: list[int] = []
            for e in entries:
                lid = e.get("legacy_file_id")
                if not _is_int(lid) or lid < 1:
                    fail("INVENTORY_ENTRY_INVALID",
                         "legacy inventory entry is missing valid legacy_file_id")
                    continue
                legacy_ids.append(int(lid))
            seen_lids: set[int] = set()
            dup_lids: list[int] = []
            for lid in legacy_ids:
                if lid in seen_lids and lid not in dup_lids:
                    dup_lids.append(lid)
                seen_lids.add(lid)
            if dup_lids:
                fail("INVENTORY_COVERAGE_MISMATCH",
                     f"inventory contains duplicate legacy_file_id: {dup_lids[:10]}")
            db_ids = set(legacy_rows)
            missing_ids = sorted(db_ids - seen_lids)
            extra_ids = sorted(seen_lids - db_ids)
            if missing_ids:
                fail("INVENTORY_COVERAGE_MISMATCH",
                     f"inventory is missing {len(missing_ids)} legacy file(s)",
                     missing_legacy_ids=missing_ids[:20])
            if extra_ids:
                fail("INVENTORY_COVERAGE_MISMATCH",
                     f"inventory lists {len(extra_ids)} unknown legacy file(s)",
                     extra_legacy_ids=extra_ids[:20])
            for e in entries:
                lid = e.get("legacy_file_id")
                if not _is_int(lid):
                    continue
                row = legacy_rows.get(int(lid))
                if not row:
                    continue
                for field in ("sha256", "size", "kind", "status"):
                    if field not in e:
                        fail("INVENTORY_ENTRY_INVALID",
                             f"legacy inventory entry for {lid} missing {field}")
                    elif (int(e[field]) if field == "size" and _is_int(e[field])
                          else e[field]) != row[field]:
                        fail("INVENTORY_ASSET_MISMATCH",
                             f"legacy inventory entry {field} differs from DB "
                             f"for {lid}", legacy_file_id=int(lid), field=field)
                if e.get("matches_db") is False:
                    fail("ASSET_DB_MISMATCH",
                         f"legacy file {lid} disk bytes differed from the DB row "
                         f"when the backup was taken", legacy_file_id=int(lid))

    # ---- logical consistency on the backup DB + copied managed assets ----
    logical_summary = None
    if schema_version == 2:
        unbacked_external = {
            str(e.get("asset_id")) for e in entries
            if isinstance(e.get("asset_id"), str) and
            e.get("managed") is False and not e.get("backup_rel")
        }
        try:
            with mig._open_precheck(backup_path) as conn:
                logical = verify_library_connection(
                    conn, root=backup_dir, cfg=None, mode=mode,
                    unverified_assets=unbacked_external,
                    managed_asset_paths={str(e["asset_id"]): str(e["backup_rel"])
                                         for e in entries if e.get("asset_id") and e.get("backup_rel")})
            logical_summary = {
                "ok": logical.get("ok"),
                "error_count": len(logical.get("errors", [])),
                "warning_count": len(logical.get("warnings", [])),
                "missing_assets": logical.get("missing_assets"),
                "missing_images": logical.get("missing_images"),
                "recorded_missing_assets": logical.get("recorded_missing_assets"),
                "index_counts": logical.get("index_counts"),
            }
            for e in logical.get("errors", []):
                if e not in result["errors"]:
                    result["errors"].append(e)
            for w in logical.get("warnings", []):
                if w not in result["warnings"]:
                    result["warnings"].append(w)
        except Exception as e:
            fail("LOGICAL_VERIFY_FAILED", f"{type(e).__name__}: {e}")
    result["logical"] = logical_summary
    result["ok"] = not result["errors"]
    result["status"] = "ok" if result["ok"] else "failed"
    return result


def _normalize_rel(path_value: str) -> tuple[str, str] | None:
    try:
        rel = pathnorm.normalize_rel_path(path_value, label="rel_path")
    except pathnorm.PathValidationError:
        return None
    return rel, pathnorm.path_key(rel)


def verify_library_connection(conn: sqlite3.Connection, *,
                              root: Path | str,
                              cfg=None, mode: str = "full",
                              include_unreferenced: bool = False,
                              unverified_assets: set[str] | None = None,
                              managed_asset_paths: dict[str, str] | None = None
                              ) -> dict[str, Any]:
    """Read-only verification against an existing (read-only) connection.

    Used by :func:`verify_library` (via an immutable/private snapshot) and by
    ``managed_v2.verify_library`` (live read queries).
    """
    root_p = Path(root).resolve()
    errors: list[dict] = []
    warnings: list[dict] = []
    report: dict[str, Any] = {
        "ok": False, "status": "failed", "checked_at": _now(),
        "schema_version": 0, "root": str(root_p), "mode": mode,
        "errors": errors, "warnings": warnings,
        "missing_pdf": 0, "missing_md": 0, "missing_assets": 0,
        "missing_images": 0, "missing_pdf_ids": [], "missing_md_ids": [],
        "missing_asset_ids": [], "missing_image_ids": [],
        "recorded_missing_assets": 0, "recorded_missing_asset_ids": [],
        "counts": {}, "index_counts": {"metadata": {}, "body": {},
                                       "asset": {}},
        "legacy": {}, "fts_errors": 0, "asset_errors": 0,
        "orphan_errors": 0, "legacy_errors": 0,
    }

    def fail(code: str, msg: str, **extra: Any) -> None:
        errors.append(_error(code, msg, **extra))

    def warn(code: str, msg: str, **extra: Any) -> None:
        warnings.append(_error(code, msg, **extra))

    schema_version = mig._schema_version(conn)
    report["schema_version"] = schema_version
    if schema_version not in (1, 2):
        fail("UNSUPPORTED_SCHEMA_VERSION",
             f"unsupported schema_version {schema_version}")
    integrity = mig._integrity_lines(conn)
    fatal, int_warn = mig._split_integrity(integrity)
    for line in fatal:
        fail("INTEGRITY_FAILED", line)
    for line in int_warn:
        warn("INTEGRITY_WARNING", line)
    for fk in mig._fk_errors(conn):
        fail("FOREIGN_KEY_FAILED", fk)
    report["integrity"] = {"integrity_check": integrity, "fatal": fatal,
                           "warnings": int_warn}
    counts = mig._table_counts(conn)
    report["counts"] = counts
    report["digests"] = _digests(conn)

    if schema_version == 1:
        report["ok"] = not errors
        report["status"] = "ok" if report["ok"] else "failed"
        return report

    # ---- v2 schema objects -------------------------------------------------
    objs = {r[0]: r[1] for r in conn.execute(
        "SELECT name, type FROM sqlite_master WHERE name IN "
        "('assets','asset_origins','paper_assets','asset_components',"
        "'asset_operations','schema_migrations','files','files_legacy',"
        "'asset_index_state','paper_index_status','tasks','task_items',"
        "'task_events','task_artifacts','tool_requests','tool_invocations')")}
    expected_objs = {
        "assets": "table", "asset_origins": "table",
        "paper_assets": "table", "asset_components": "table",
        "asset_operations": "table", "schema_migrations": "table",
        "asset_index_state": "table", "paper_index_status": "table",
        "files_legacy": "table", "files": "view",
        "tasks": "table", "task_items": "table", "task_events": "table",
        "task_artifacts": "table", "tool_requests": "table",
        "tool_invocations": "table",
    }
    for name, typ in expected_objs.items():
        if objs.get(name) != typ:
            fail("SCHEMA_OBJECT_MISSING",
                 f"expected {name} to be a {typ}, got {objs.get(name)!r}")
    try:
        av = conn.execute(
            "SELECT value FROM meta WHERE key='assets_schema_version'"
        ).fetchone()
        if not av or str(av[0]) != "2":
            fail("SCHEMA_VERSION_INVALID", "meta.assets_schema_version != 2")
    except sqlite3.DatabaseError as e:
        fail("SCHEMA_VERSION_INVALID", str(e))
    triggers = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND "
        "tbl_name='files'")}
    for tr in ("files_readonly_insert", "files_readonly_update",
               "files_readonly_delete"):
        if tr not in triggers:
            fail("READONLY_TRIGGER_MISSING", f"trigger {tr} missing")
    tool_triggers = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND "
        "tbl_name='tool_invocations'")}
    for tr in ("tool_invocations_no_update", "tool_invocations_no_delete"):
        if tr not in tool_triggers:
            fail("APPEND_ONLY_TRIGGER_MISSING", f"trigger {tr} missing")
    try:
        ml_cols = {r[1] for r in conn.execute("PRAGMA table_info(merge_log)")}
        for col in v2schema.MERGE_LOG_COLUMNS:
            if col not in ml_cols:
                fail("SCHEMA_COLUMN_MISSING", f"merge_log missing {col}")
        pt_cols = {r[1] for r in conn.execute("PRAGMA table_info(paper_tags)")}
        for col in v2schema.PAPER_TAGS_COLUMNS:
            if col not in pt_cols:
                fail("SCHEMA_COLUMN_MISSING", f"paper_tags missing {col}")
    except sqlite3.DatabaseError as e:
        fail("SCHEMA_CHECK_FAILED", str(e))

    # ---- all assets (all kinds, including history/images) -----------------
    asset_info: dict[str, dict[str, Any]] = {}
    asset_state_counts: dict[str, int] = {}
    missing_asset_ids: list[str] = []
    missing_image_ids: list[str] = []
    recorded_missing_ids: list[str] = []
    asset_errors = 0
    try:
        arows = conn.execute(
            "SELECT a.*, ais.state AS idx_state, "
            "ais.indexed_sha256 AS idx_sha, ais.error AS idx_error "
            "FROM assets a LEFT JOIN asset_index_state ais "
            "ON ais.asset_id=a.asset_id ORDER BY a.asset_id").fetchall()
    except sqlite3.DatabaseError as e:
        fail("ASSETS_UNREADABLE", str(e))
        arows = []
    for r in arows:
        asset = dict(r)
        aid = str(asset["asset_id"])
        kind = str(asset["kind"])
        unverified = bool(unverified_assets and aid in unverified_assets)
        managed_path = (managed_asset_paths or {}).get(aid)
        if managed_path:
            candidate = pathnorm.safe_join(root_p, managed_path)
            path = candidate if _exists(candidate) else None
        else:
            path = None if unverified else _resolve_existing_asset(asset, root_p, cfg)[0]
        exists = path is not None
        unverified_missing = False
        actual_sha = actual_size = None
        valid = False
        if exists:
            try:
                actual_size = _file_size(path)
                do_hash = mode == "full" or kind == "md"
                if do_hash:
                    actual_sha = _file_sha(path)
                size_ok = actual_size == int(asset["size"])
                sha_ok = (actual_sha == str(asset["sha256"])
                          if do_hash else True)
                valid = size_ok and sha_ok
                if not size_ok:
                    fail("ASSET_SIZE_MISMATCH",
                         f"asset {aid} size {actual_size} != {asset['size']}",
                         asset_id=aid)
                if do_hash and not sha_ok:
                    fail("ASSET_SHA_MISMATCH",
                         f"asset {aid} sha256 mismatch", asset_id=aid)
            except OSError as e:
                fail("ASSET_UNREADABLE", f"asset {aid}: {e}", asset_id=aid)
                valid = False
        else:
            # A missing file whose asset row and index state both consistently
            # record 'missing' is an intentional/recorded state (e.g. managed
            # copy purged when the paper was deleted), not index corruption.
            if asset["status"] == "missing" and asset["idx_state"] == "missing":
                warn("ASSET_MISSING_RECORDED",
                     f"asset {aid} is recorded as missing (file absent)",
                     asset_id=aid)
                recorded_missing_ids.append(aid)
            elif unverified and asset["status"] == "available" and \
                    asset["idx_state"] == "indexed" and \
                    (asset["idx_sha"] or "") == str(asset["sha256"]):
                # External original not copied into the backup (or an
                # unbacked asset): verify its DB/index bookkeeping only.
                unverified_missing = True
                valid = True
            elif unverified and asset["status"] == "error" and \
                    asset["idx_state"] == "error":
                unverified_missing = True
                valid = False
            else:
                fail("ASSET_MISSING", f"asset {aid} file is missing",
                     asset_id=aid)
        recorded_missing = (not exists and asset["status"] == "missing" and
                            asset["idx_state"] == "missing")
        if not valid and not recorded_missing and not unverified_missing:
            asset_errors += 1
            if aid not in missing_asset_ids:
                missing_asset_ids.append(aid)
            if kind == "image":
                missing_image_ids.append(aid)
        idx_state = asset["idx_state"]
        if idx_state is not None:
            asset_state_counts[idx_state] = asset_state_counts.get(idx_state, 0) + 1
        if idx_state is None:
            fail("ASSET_INDEX_STATE_MISSING",
                 f"asset {aid} has no asset_index_state row", asset_id=aid)
        else:
            if idx_state == "indexed":
                if (asset["idx_sha"] or "") != str(asset["sha256"]):
                    fail("ASSET_INDEX_SHA_MISMATCH",
                         f"asset {aid} indexed_sha256 != assets.sha256",
                         asset_id=aid)
                if asset["status"] != "available" or not valid:
                    fail("ASSET_INDEX_STATE_MISMATCH",
                         f"asset {aid} marked indexed but file/status invalid",
                         asset_id=aid)
            elif idx_state in ("pending", "stale"):
                warn("ASSET_INDEX_NOT_CONVERGED",
                     f"asset {aid} index state is {idx_state}",
                     asset_id=aid)
                if asset["status"] == "available" and valid:
                    pass
                elif asset["status"] == "missing":
                    fail("ASSET_INDEX_STATE_MISMATCH",
                         f"asset {aid} index state {idx_state} but status missing",
                         asset_id=aid)
            elif idx_state == "missing":
                if exists or asset["status"] != "missing":
                    fail("ASSET_INDEX_STATE_MISMATCH",
                         f"asset {aid} index state missing but file exists/"
                         f"status={asset['status']}", asset_id=aid)
            elif idx_state == "error":
                if asset["status"] != "error":
                    fail("ASSET_INDEX_STATE_MISMATCH",
                         f"asset {aid} index state error but status="
                         f"{asset['status']}", asset_id=aid)
            else:
                fail("ASSET_INDEX_STATE_INVALID",
                     f"asset {aid} invalid index state {idx_state!r}",
                     asset_id=aid)
        if asset["status"] == "missing" and exists:
            fail("ASSET_STATUS_INCONSISTENT",
                 f"asset {aid} status missing but file exists", asset_id=aid)
        if asset["status"] == "error" and valid:
            fail("ASSET_STATUS_INCONSISTENT",
                 f"asset {aid} status error but file matches row", asset_id=aid)
        if asset["status"] not in ("available", "missing", "error"):
            fail("ASSET_STATUS_INVALID",
                 f"asset {aid} invalid status {asset['status']!r}",
                 asset_id=aid)
        asset_info[aid] = {
            "row": asset, "kind": kind, "path": path, "exists": exists,
            "valid": valid, "actual_size": actual_size,
            "actual_sha": actual_sha, "idx_state": idx_state,
            "idx_sha": asset["idx_sha"], "status": asset["status"],
            "unverified_missing": unverified_missing,
        }
    report["missing_asset_ids"] = sorted(missing_asset_ids)
    report["missing_assets"] = len(missing_asset_ids)
    report["missing_image_ids"] = sorted(missing_image_ids)
    report["missing_images"] = len(missing_image_ids)
    report["recorded_missing_asset_ids"] = sorted(recorded_missing_ids)
    report["recorded_missing_assets"] = len(recorded_missing_ids)
    report["asset_errors"] = asset_errors
    report["index_counts"]["asset"] = asset_state_counts

    # ---- asset_origins / components / paper_assets -------------------------
    try:
        for o in conn.execute(
                "SELECT o.*, a.asset_id AS aid FROM asset_origins o "
                "LEFT JOIN assets a ON a.asset_id=o.asset_id ORDER BY o.origin_id"):
            if o["aid"] is None:
                fail("ORIGIN_ORPHAN", f"asset_origins row {o['origin_id']} orphan")
                report["orphan_errors"] += 1
            norm = pathnorm.normalize_abs_path(o["path_raw"])
            if norm and norm != (o["path_norm"] or ""):
                fail("ORIGIN_PATH_NORM_MISMATCH",
                     f"asset_origins {o['origin_id']} path_norm mismatch")
    except sqlite3.DatabaseError as e:
        fail("ORIGINS_UNREADABLE", str(e))
    try:
        for c in conn.execute(
                "SELECT ac.*, p.asset_id AS pid, ch.asset_id AS cid "
                "FROM asset_components ac "
                "LEFT JOIN assets p ON p.asset_id=ac.parent_asset_id "
                "LEFT JOIN assets ch ON ch.asset_id=ac.child_asset_id "
                "ORDER BY ac.parent_asset_id, ac.relation, ac.relative_path"):
            if c["pid"] is None or c["cid"] is None:
                fail("COMPONENT_ORPHAN",
                     f"component {c['parent_asset_id']}/{c['relative_path']} orphan")
                report["orphan_errors"] += 1
                continue
            norm = _normalize_rel(c["relative_path"] or "")
            if norm is None:
                fail("COMPONENT_INVALID_PATH",
                     f"component path invalid: {c['relative_path']!r}")
            elif norm[1] != (c["path_key"] or ""):
                fail("COMPONENT_PATH_KEY_MISMATCH",
                     f"component {c['relative_path']!r} path_key mismatch")
    except sqlite3.DatabaseError as e:
        fail("COMPONENTS_UNREADABLE", str(e))

    links_by_paper_kind: dict[tuple[int, str], list[dict]] = {}
    links_by_paper: dict[int, list[dict]] = {}
    try:
        prow = conn.execute("SELECT id, pdf_status, md_status FROM papers "
                            "ORDER BY id").fetchall()
        paper_status = {int(r["id"]): (r["pdf_status"], r["md_status"])
                        for r in prow}
    except sqlite3.DatabaseError as e:
        fail("PAPERS_UNREADABLE", str(e))
        paper_status = {}
    try:
        for l in conn.execute(
                "SELECT pa.*, a.kind AS asset_kind, a.asset_id AS aid "
                "FROM paper_assets pa LEFT JOIN assets a "
                "ON a.asset_id=pa.asset_id ORDER BY pa.link_id"):
            lid = int(l["link_id"])
            if l["aid"] is None:
                fail("LINK_ORPHAN_ASSET",
                     f"paper_assets link {lid} references missing asset",
                     link_id=lid)
                report["orphan_errors"] += 1
            if int(l["paper_id"]) not in paper_status:
                fail("LINK_ORPHAN_PAPER",
                     f"paper_assets link {lid} references missing paper",
                     link_id=lid)
                report["orphan_errors"] += 1
            if l["role"] not in ("primary", "supplement", "chapter",
                                 "previous", "other"):
                fail("LINK_INVALID_ROLE", f"link {lid} invalid role {l['role']!r}")
            if l["status"] not in ("indexed", "duplicate", "ignored",
                                   "superseded"):
                fail("LINK_INVALID_STATUS",
                     f"link {lid} invalid status {l['status']!r}")
            if int(l["search_enabled"] or 0) not in (0, 1):
                fail("LINK_INVALID_SEARCH_ENABLED",
                     f"link {lid} invalid search_enabled")
            leg = l["legacy_file_id"]
            if leg is not None and not conn.execute(
                    "SELECT 1 FROM files_legacy WHERE id=?", (int(leg),)).fetchone():
                fail("LEGACY_FILE_MISSING",
                     f"link {lid} legacy_file_id {leg} missing in files_legacy",
                     link_id=lid)
            d = dict(l)
            links_by_paper.setdefault(int(l["paper_id"]), []).append(d)
            if l["asset_kind"]:
                links_by_paper_kind.setdefault(
                    (int(l["paper_id"]), str(l["asset_kind"])), []).append(d)
    except sqlite3.DatabaseError as e:
        fail("LINKS_UNREADABLE", str(e))
    try:
        for dup in conn.execute(
                "SELECT pa.paper_id, a.kind, COUNT(*) n FROM paper_assets pa "
                "JOIN assets a ON a.asset_id=pa.asset_id WHERE pa.role='primary' "
                "AND pa.status<>'superseded' GROUP BY pa.paper_id, a.kind "
                "HAVING n>1"):
            fail("MULTIPLE_ACTIVE_PRIMARY",
                 f"paper {dup['paper_id']} kind {dup['kind']} has {dup['n']} "
                 f"active primary links", paper_id=int(dup["paper_id"]))
    except sqlite3.DatabaseError:
        pass

    def _link_usable(link: dict) -> bool:
        info = asset_info.get(str(link.get("asset_id")))
        if not info:
            return False
        return (info["status"] == "available" and info["valid"] and
                info["idx_state"] == "indexed" and
                (info["idx_sha"] or "") == str(info["row"]["sha256"]))

    missing_pdf_ids: list[int] = []
    missing_md_ids: list[int] = []
    for pid, (pdf_st, md_st) in sorted(paper_status.items()):
        for kind, bucket, stored in (("pdf", missing_pdf_ids, pdf_st),
                                     ("md", missing_md_ids, md_st)):
            active = [l for l in links_by_paper_kind.get((pid, kind), [])
                      if l["status"] != "superseded"]
            if active:
                if not any(_link_usable(l) for l in active):
                    bucket.append(pid)
            elif stored == "available":
                bucket.append(pid)
    report["missing_pdf_ids"] = missing_pdf_ids[:50]
    report["missing_pdf"] = len(missing_pdf_ids)
    report["missing_md_ids"] = missing_md_ids[:50]
    report["missing_md"] = len(missing_md_ids)

    # ---- legacy read-only view mapping -------------------------------------
    try:
        n_legacy = int(conn.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0])
        n_view = int(conn.execute("SELECT COUNT(*) FROM files").fetchone()[0])
        report["legacy"] = {"files_legacy_rows": n_legacy,
                            "files_view_rows": n_view}
        expected_view = v2schema.FILES_VIEW_SQL.replace(
            "CREATE VIEW files AS", "", 1)
        cols = v2schema.VIEW_COLUMNS
        diff1 = int(conn.execute(
            f"SELECT COUNT(*) FROM (SELECT {cols} FROM files "
            f"EXCEPT SELECT {cols} FROM ({expected_view}))").fetchone()[0])
        diff2 = int(conn.execute(
            f"SELECT COUNT(*) FROM (SELECT {cols} FROM ({expected_view}) "
            f"EXCEPT SELECT {cols} FROM files)").fetchone()[0])
        if diff1 or diff2:
            fail("FILES_VIEW_DRIFT",
                 f"files view differs from legacy/asset mapping "
                 f"(view-extra={diff1}, expected-extra={diff2})")
            report["legacy_errors"] += 1
        for dup in conn.execute(
                "SELECT id FROM files GROUP BY id HAVING COUNT(*)>1"):
            fail("FILES_VIEW_DUPLICATE_ID",
                 f"files view id {dup['id']} is not unique")
            report["legacy_errors"] += 1
        superseded_in_view = int(conn.execute(
            "SELECT COUNT(*) FROM paper_assets pa JOIN files_legacy l "
            "ON l.id=pa.legacy_file_id JOIN files f ON f.id=l.id "
            "WHERE pa.status='superseded'").fetchone()[0])
        if superseded_in_view:
            fail("SUPERSEDED_LINK_IN_VIEW",
                 f"{superseded_in_view} superseded links are visible in files")
            report["legacy_errors"] += 1
        unlinked = [int(r[0]) for r in conn.execute(
            "SELECT l.id FROM files_legacy l LEFT JOIN paper_assets pa "
            "ON pa.legacy_file_id=l.id WHERE pa.link_id IS NULL "
            "ORDER BY l.id")]
        report["legacy"]["unlinked_legacy_rows"] = len(unlinked)
        if unlinked:
            warn("FILES_LEGACY_UNLINKED",
                 f"{len(unlinked)} files_legacy rows have no current link "
                 f"(expected while a merge is active)",
                 count=len(unlinked), ids=unlinked[:20])
        report["legacy"]["legacy_links"] = int(conn.execute(
            "SELECT COUNT(*) FROM paper_assets "
            "WHERE legacy_file_id IS NOT NULL").fetchone()[0])
    except sqlite3.DatabaseError as e:
        fail("LEGACY_MAPPING_CHECK_FAILED", str(e))
        report["legacy_errors"] += 1

    # ---- FTS + index state reconciliation ----------------------------------
    try:
        paper_rows = conn.execute(
            "SELECT id, title, journal, abstract, keywords, notes FROM papers "
            "ORDER BY id").fetchall()
        authors_map: dict[int, str] = {}
        for r in conn.execute(
                "SELECT pa.paper_id, a.name FROM paper_authors pa JOIN authors a "
                "ON a.id=pa.author_id ORDER BY pa.paper_id, pa.position"):
            authors_map[int(r["paper_id"])] = (
                (authors_map.get(int(r["paper_id"])) + " " + str(r["name"])).strip()
                if int(r["paper_id"]) in authors_map else str(r["name"]))
        fts_rows: dict[int, list[dict]] = {}
        for r in conn.execute(
                "SELECT rowid AS rid, papers_id, title, journal, abstract, "
                "authors_text, keywords, notes, md_body FROM papers_fts "
                "ORDER BY papers_id"):
            fts_rows.setdefault(int(r["papers_id"]), []).append(dict(r))
        fts3_rows: dict[int, list[str]] = {}
        for r in conn.execute(
                "SELECT papers_id, body FROM papers_fts3 ORDER BY papers_id, rowid"):
            fts3_rows.setdefault(int(r["papers_id"]), []).append(r["body"] or "")
        pis_rows = {}
        try:
            for r in conn.execute("SELECT * FROM paper_index_status"):
                pis_rows[int(r["paper_id"])] = dict(r)
        except sqlite3.DatabaseError as e:
            fail("PAPER_INDEX_STATUS_UNREADABLE", str(e))
        paper_ids = {int(r["id"]) for r in paper_rows}
        for pid in sorted(set(fts_rows) - paper_ids):
            fail("FTS_ORPHAN", f"papers_fts row for missing paper {pid}",
                 paper_id=pid)
            report["fts_errors"] += 1
        for pid in sorted(set(fts3_rows) - paper_ids):
            fail("FTS3_ORPHAN", f"papers_fts3 row for missing paper {pid}",
                 paper_id=pid)
            report["fts_errors"] += 1
        meta_counts: dict[str, int] = {}
        body_counts: dict[str, int] = {}
        for p in paper_rows:
            pid = int(p["id"])
            exp_meta = {
                "title": p["title"] or "",
                "journal": p["journal"] or "",
                "abstract": p["abstract"] or "",
                "authors_text": authors_map.get(pid, ""),
                "keywords": p["keywords"] or "",
                "notes": p["notes"] or "",
            }
            rows_for_pid = fts_rows.get(pid, [])
            if not rows_for_pid:
                fail("FTS_ROW_MISSING", f"paper {pid} has no papers_fts row",
                     paper_id=pid)
                report["fts_errors"] += 1
                stored = None
                md_body = ""
            else:
                if len(rows_for_pid) > 1:
                    fail("FTS_DUPLICATE",
                         f"paper {pid} has {len(rows_for_pid)} papers_fts rows",
                         paper_id=pid)
                    report["fts_errors"] += 1
                stored = rows_for_pid[0]
                md_body = stored["md_body"] or ""
                drift = [k for k, v in exp_meta.items()
                         if (stored.get(k) or "") != v]
                if drift:
                    fail("INDEX_METADATA_DRIFT",
                         f"paper {pid} FTS metadata drift: {', '.join(drift)}",
                         paper_id=pid)
                    report["fts_errors"] += 1
            fts3_list = fts3_rows.get(pid, [])
            if not fts3_list:
                fail("FTS3_ROW_MISSING", f"paper {pid} has no papers_fts3 row",
                     paper_id=pid)
                report["fts_errors"] += 1
            else:
                if len(fts3_list) > 1:
                    fail("FTS3_DUPLICATE",
                         f"paper {pid} has {len(fts3_list)} papers_fts3 rows",
                         paper_id=pid)
                    report["fts_errors"] += 1
                exp_fts3 = " ".join(filter(None, [
                    exp_meta["title"], exp_meta["journal"],
                    exp_meta["abstract"], exp_meta["authors_text"],
                    exp_meta["keywords"], exp_meta["notes"], md_body]))
                if fts3_list[0] != exp_fts3:
                    fail("INDEX_FTS3_DRIFT",
                         f"paper {pid} papers_fts3 body differs from metadata+body",
                         paper_id=pid)
                    report["fts_errors"] += 1
            # expected body from active search-enabled indexed md links
            active_md = [l for l in links_by_paper_kind.get((pid, "md"), [])
                         if l["status"] != "superseded" and
                         int(l["search_enabled"] or 0) == 1]
            active_md.sort(key=lambda l: (0 if l["role"] == "primary" else 1,
                                          int(l["link_id"])))
            source_entries: list[dict[str, Any]] = []
            for l in active_md:
                info = asset_info.get(str(l["asset_id"]))
                if not info:
                    continue
                row = info["row"]
                source_entries.append({
                    "link_id": int(l["link_id"]),
                    "asset_id": str(l["asset_id"]),
                    "role": l["role"],
                    "search_enabled": int(l["search_enabled"] or 0),
                    "status": l["status"],
                    "sha256": row["sha256"],
                    "index_state": info["idx_state"],
                    "indexed_sha256": info["idx_sha"],
                })
            expected_source_key = indexing.source_key_from_entries(source_entries)
            expected_body_sha = hashlib.sha256(
                (md_body or "").encode("utf-8")).hexdigest()
            expected_body_chars = len(md_body or "")
            texts: list[str] = []
            usable_n = 0
            pending_only = True
            expected_unknown = False
            for l in active_md:
                info = asset_info.get(str(l["asset_id"]))
                if info and _link_usable(l):
                    if info.get("unverified_missing") or info.get("path") is None:
                        expected_unknown = True
                        continue
                    try:
                        data = indexing._read_asset_bytes(info["path"])
                        texts.append(data.decode("utf-8", errors="replace"))
                        usable_n += 1
                    except OSError:
                        pass
                elif info and info["idx_state"] not in ("missing", "error"):
                    pending_only = False
                else:
                    pending_only = False
            if expected_unknown:
                exp_status = None
                exp_body = None
            elif not active_md:
                exp_status = "missing"
                exp_body = ""
            elif usable_n == len(active_md):
                exp_status = "indexed"
                exp_body = "\n".join(texts)[:indexing.FTS_MD_LIMIT]
            elif usable_n > 0:
                exp_status = "partial"
                exp_body = "\n".join(texts)[:indexing.FTS_MD_LIMIT]
            elif pending_only:
                exp_status = "stale"
                exp_body = None
            else:
                exp_status = "error"
                exp_body = None
            if not expected_unknown and exp_body is not None and \
                    md_body != exp_body:
                fail("INDEX_BODY_DRIFT",
                     f"paper {pid} FTS md_body differs from active indexed links",
                     paper_id=pid)
                report["fts_errors"] += 1
            pis = pis_rows.get(pid)
            if pis is None:
                fail("PAPER_INDEX_STATUS_MISSING",
                     f"paper {pid} has no paper_index_status row", paper_id=pid)
            else:
                ms = pis["metadata_status"]
                bs = pis["body_status"]
                meta_counts[ms] = meta_counts.get(ms, 0) + 1
                body_counts[bs] = body_counts.get(bs, 0) + 1
                if ms not in indexing.METADATA_STATUSES:
                    fail("METADATA_STATUS_INVALID",
                         f"paper {pid} invalid metadata_status {ms!r}",
                         paper_id=pid)
                if bs not in indexing.BODY_STATUSES:
                    fail("BODY_STATUS_INVALID",
                         f"paper {pid} invalid body_status {bs!r}",
                         paper_id=pid)
                if (pis.get("body_sha256") or "") != expected_body_sha:
                    fail("INDEX_BODY_SHA_DRIFT",
                         f"paper {pid} body_sha256 does not match FTS md_body",
                         paper_id=pid)
                    report["fts_errors"] += 1
                try:
                    cur_body_chars = int(pis.get("body_chars") or 0)
                except (TypeError, ValueError):
                    cur_body_chars = None
                if cur_body_chars != expected_body_chars:
                    fail("INDEX_BODY_CHARS_DRIFT",
                         f"paper {pid} body_chars {pis.get('body_chars')!r} "
                         f"!= {expected_body_chars}", paper_id=pid)
                    report["fts_errors"] += 1
                # On a failed rebuild the previous body (and its source key)
                # is intentionally preserved, so only successful generations
                # (indexed/partial/missing) must match the current links.
                if exp_status in ("indexed", "partial", "missing") and \
                        (pis.get("body_source_key") or "") != expected_source_key:
                    fail("INDEX_BODY_SOURCE_KEY_DRIFT",
                         f"paper {pid} body_source_key does not match active "
                         f"Markdown link descriptors", paper_id=pid)
                    report["fts_errors"] += 1
                if ms != "indexed":
                    warn("METADATA_NOT_INDEXED",
                         f"paper {pid} metadata_status is {ms}", paper_id=pid)
                if exp_status is not None:
                    if bs in ("stale", "pending"):
                        warn("BODY_NOT_CONVERGED",
                             f"paper {pid} body_status is {bs}", paper_id=pid)
                    elif bs != exp_status:
                        if exp_status in ("stale", "error"):
                            warn("BODY_STATUS_DRIFT",
                                 f"paper {pid} body_status {bs} != expected "
                                 f"{exp_status}", paper_id=pid)
                        else:
                            fail("BODY_STATUS_DRIFT",
                                 f"paper {pid} body_status {bs} != expected "
                                 f"{exp_status}", paper_id=pid)
                            report["fts_errors"] += 1
        report["index_counts"]["metadata"] = meta_counts
        report["index_counts"]["body"] = body_counts
    except sqlite3.DatabaseError as e:
        fail("FTS_CHECK_FAILED", str(e))

    # ---- orphan assets / unreferenced managed files -----------------------
    try:
        unlinked_assets = [r[0] for r in conn.execute(
            "SELECT a.asset_id FROM assets a LEFT JOIN paper_assets pa "
            "ON pa.asset_id=a.asset_id AND pa.status<>'superseded' "
            "WHERE pa.link_id IS NULL ORDER BY a.asset_id")]
        report["index_counts"]["unlinked_assets"] = len(unlinked_assets)
        if unlinked_assets:
            warn("ASSET_UNLINKED",
                 f"{len(unlinked_assets)} assets are not linked to any active "
                 f"paper_asset (history/unreferenced assets are legal)",
                 count=len(unlinked_assets), ids=unlinked_assets[:20])
    except sqlite3.DatabaseError:
        pass
    if include_unreferenced:
        referenced = set()
        for l in links_by_paper.values():
            pass
        for aid, info in asset_info.items():
            if info["path"] is not None:
                referenced.add(pathnorm.normalize_abs_path(info["path"]))
            row = info["row"]
            if row.get("origin_path"):
                referenced.add(pathnorm.normalize_abs_path(row["origin_path"]))
        for base in (root_p / "data" / "library", root_p / "data" / "mineru"):
            if not base.is_dir():
                continue
            extra = []
            try:
                for p in base.rglob("*"):
                    if not p.is_file():
                        continue
                    if pathnorm.normalize_abs_path(p) not in referenced:
                        extra.append(str(p))
                        if len(extra) >= 50:
                            break
            except OSError:
                continue
            if extra:
                warn("UNREFERENCED_MANAGED_FILES",
                     f"{len(extra)}+ files under {base} are not referenced "
                     f"by any asset", paths=extra[:20])

    # ---- migration manifest cross-check ------------------------------------
    try:
        for m in conn.execute(
                "SELECT * FROM schema_migrations ORDER BY id"):
            d = dict(m)
            bp = d.get("backup_path")
            if bp:
                if _exists(bp):
                    if d.get("backup_sha256") and _file_sha(bp) != d["backup_sha256"]:
                        fail("MIGRATION_BACKUP_TAMPERED",
                             f"schema_migrations backup sha mismatch: {bp}")
                else:
                    warn("MIGRATION_BACKUP_MISSING",
                         f"recorded migration backup not found: {bp}")
            mp = d.get("manifest_path")
            if mp:
                if _exists(mp):
                    try:
                        rep = json.loads(d.get("report_json") or "{}")
                        exp = rep.get("manifest_sha256") if isinstance(rep, dict) else None
                        if exp and _file_sha(mp) != exp:
                            fail("MIGRATION_MANIFEST_TAMPERED",
                                 f"migration manifest sha mismatch: {mp}")
                    except ValueError:
                        warn("MIGRATION_REPORT_CORRUPT",
                             f"schema_migrations report_json invalid for {d.get('migration_id')}")
                else:
                    warn("MIGRATION_MANIFEST_MISSING",
                         f"recorded migration manifest not found: {mp}")
    except sqlite3.DatabaseError:
        pass

    report["ok"] = not errors
    report["status"] = "ok" if report["ok"] else "failed"
    return report


def verify_library(db_path: Path | str, *, root: Path | str | None = None,
                   cfg=None, mode: str = "full",
                   include_unreferenced: bool = False,
                   allow_real_data: bool = False,
                   unverified_assets: set[str] | None = None,
                   managed_asset_paths: dict[str, str] | None = None) -> dict[str, Any]:
    """Strictly read-only library verification (never creates sidecars/jobs)."""
    db_path = Path(db_path)
    if _protected_real(db_path) and not allow_real_data:
        return _refused("verify", db_path)
    if not db_path.is_file():
        return {"ok": False, "status": "failed",
                "errors": [_error("DB_NOT_FOUND", f"database not found: {db_path}")],
                "warnings": []}
    root_p = (Path(root) if root is not None
              else mig._infer_root(db_path)).resolve()
    try:
        with mig._open_precheck(db_path) as conn:
            return verify_library_connection(
                conn, root=root_p, cfg=cfg, mode=mode,
                include_unreferenced=include_unreferenced,
                unverified_assets=unverified_assets, managed_asset_paths=managed_asset_paths)
    except (sqlite3.DatabaseError, OSError) as e:
        return {"ok": False, "status": "failed",
                "errors": [_error("DB_UNREADABLE",
                                  f"{type(e).__name__}: {e}")],
                "warnings": []}


# --------------------------------------------------------------- restore

def _sidecar_paths(target: Path) -> list[Path]:
    return [Path(str(target) + s) for s in ("-wal", "-shm", "-journal")]


def _exclusive_open_possible(target: Path) -> bool:
    """Windows: detect any open handle (sharing violation) on the target."""
    if sys.platform != "win32":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        CreateFileW = k32.CreateFileW
        CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                                wintypes.DWORD, wintypes.LPVOID,
                                wintypes.DWORD, wintypes.DWORD,
                                wintypes.HANDLE]
        CreateFileW.restype = wintypes.HANDLE
        invalid = wintypes.HANDLE(-1).value
        h = CreateFileW(str(target), 0x80000000 | 0x40000000, 0, None,
                        3, 0x80, None)
        if h == invalid:
            err = ctypes.get_last_error()
            if err in (32, 33):          # sharing / lock violation
                return False
            return True
        k32.CloseHandle(h)
        return True
    except Exception:
        return True


def _check_target_unlocked(target: Path) -> tuple[bool, str]:
    if not target.exists():
        return True, ""
    if not _exclusive_open_possible(target):
        return False, ("target database is open/locked by another process; "
                       "stop the service before restoring")
    try:
        conn = sqlite3.connect(str(target), timeout=1, isolation_level=None)
        try:
            conn.execute("PRAGMA busy_timeout=1000")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("ROLLBACK")
        finally:
            conn.close()
        return True, ""
    except sqlite3.OperationalError as e:
        return False, f"target database is locked/in use: {e}"
    except sqlite3.DatabaseError:
        # non-sqlite/empty current target: still replaceable after raw backup
        return True, ""


def _save_sidecars(target: Path, dest_dir: Path) -> dict[str, dict]:
    info: dict[str, dict] = {}
    dest_dir.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm", "-journal"):
        sp = Path(str(target) + suffix)
        if _exists(sp):
            shutil.copyfile(str(mig._io_path(sp)),
                            str(mig._io_path(dest_dir / sp.name)))
            info[suffix] = {"name": sp.name, "size": _file_size(sp),
                            "sha256": _file_sha(sp),
                            "saved_as": str(dest_dir / sp.name)}
    return info


class _RestorePostVerifyFailed(RuntimeError):
    """Internal signal: post-restore verification failed -> roll back."""


def restore_backup(backup_dir: Path | str, *, target_db: Path | str | None = None,
                   root: Path | str | None = None, mode: str = "db+assets",
                   dry_run: bool = False, allow_real_data: bool = False,
                   backup_parent: Path | str | None = None,
                   cfg=None) -> dict[str, Any]:
    """Restore a verified backup over the target database (+ managed assets)."""
    backup_dir = Path(backup_dir)
    manifest_path = backup_dir / "manifest.json"
    result: dict[str, Any] = {
        "ok": False, "status": "failed", "dry_run": bool(dry_run),
        "backup_dir": str(backup_dir), "errors": [], "warnings": [],
        "checked_at": _now(),
    }
    # Refuse a protected-real explicit target BEFORE reading/validating the
    # backup manifest (a refusal must not depend on manifest contents/order).
    if target_db is not None and not allow_real_data:
        early_target = Path(target_db)
        if _protected_real(early_target):
            return _refused("restore", early_target)
    if not _exists(manifest_path):
        result["errors"].append(_error(
            "MANIFEST_MISSING", f"manifest not found: {manifest_path}"))
        return result
    try:
        manifest = _read_json(manifest_path)
    except Exception as e:
        result["errors"].append(_error("MANIFEST_CORRUPT", str(e)))
        return result
    if target_db is None:
        target_db = manifest.get("source_db")
    if not target_db:
        result["errors"].append(_error(
            "TARGET_DB_UNKNOWN", "target_db is required (manifest has no source_db)"))
        return result
    target = Path(target_db)
    if _protected_real(target) and not allow_real_data:
        return _refused("restore", target)
    root_p = (Path(root) if root is not None
              else Path(manifest.get("root") or mig._infer_root(target))).resolve()
    result["target_db"] = str(target)
    result["root"] = str(root_p)
    if _path_within(target, backup_dir) or \
            mig._inside_existing_backup_dir(target):
        result["status"] = "refused"
        result["errors"].append(_error(
            "TARGET_INSIDE_BACKUP_DIR",
            "target_db must not be inside the backup directory or any "
            "existing backup directory"))
        return result
    vb = verify_backup(backup_dir, root=root_p, check_assets=True,
                       allow_real_data=allow_real_data, cfg=cfg)
    result["backup_verification"] = {
        "ok": vb.get("ok"), "errors": vb.get("errors"),
        "warnings": vb.get("warnings"),
        "manifest_sha256": vb.get("manifest_sha256"),
        "backup_sha256": vb.get("backup_sha256"),
    }
    if not vb.get("ok"):
        result["status"] = "refused" if vb.get("status") == "refused" else "failed"
        result["errors"] = vb.get("errors") or [
            _error("BACKUP_INVALID", "backup verification failed")]
        return result
    backup_path = backup_dir / str(manifest["backup_file"])
    backup_sha = manifest.get("backup_sha256") or _file_sha(backup_path)

    entries: list[dict] = []
    assets_meta = manifest.get("assets") or {}
    if mode == "db+assets" and assets_meta.get("included"):
        entries, inv_errors = _load_inventory(
            backup_dir, manifest,
            v2_required=(manifest.get("manifest_version") == 2 or
                         manifest.get("kind") == BACKUP_KIND))
        result["errors"].extend(inv_errors)
        if inv_errors:
            return result
    unbacked_external = {
        str(e.get("asset_id")) for e in entries
        if isinstance(e.get("asset_id"), str) and
        e.get("managed") is False and not e.get("backup_rel")
    }
    asset_plan: list[tuple[Path, Path, str, int]] = []
    for e in entries:
        brel = e.get("backup_rel")
        if not brel:
            continue
        try:
            rel = pathnorm.normalize_rel_path(str(brel), label="backup_rel")
        except pathnorm.PathValidationError as ex:
            result["errors"].append(_error(
                "ASSET_PATH_UNSAFE", str(ex), asset_id=e.get("asset_id")))
            continue
        if not _is_managed_rel(rel):
            result["errors"].append(_error(
                "ASSET_PATH_NOT_MANAGED",
                f"refusing to restore non-managed asset path {rel!r}"))
            continue
        src = backup_dir / rel
        try:
            pathnorm.ensure_within(backup_dir, src)
            target_file = pathnorm.safe_join(root_p, rel)
        except pathnorm.PathValidationError as ex:
            result["errors"].append(_error("ASSET_PATH_UNSAFE", str(ex)))
            continue
        exp_sha = e.get("actual_sha256") or e.get("sha256")
        exp_size = e.get("actual_size")
        if exp_size is None:
            exp_size = e.get("size")
        if not _exists(src):
            result["errors"].append(_error(
                "ASSET_BACKUP_MISSING", f"backup asset missing: {rel}"))
            continue
        if exp_size is not None and _file_size(src) != int(exp_size):
            result["errors"].append(_error(
                "ASSET_BACKUP_SIZE_MISMATCH", f"backup asset size mismatch: {rel}"))
            continue
        if exp_sha and _file_sha(src) != exp_sha:
            result["errors"].append(_error(
                "ASSET_BACKUP_TAMPERED", f"backup asset sha mismatch: {rel}"))
            continue
        # only the managed roots are write targets
        ok_managed = False
        for sub in ("library", "mineru"):
            try:
                pathnorm.ensure_within(root_p / "data" / sub, target_file)
                ok_managed = True
                break
            except pathnorm.PathValidationError:
                continue
        if not ok_managed:
            result["errors"].append(_error(
                "ASSET_TARGET_NOT_MANAGED",
                f"restore target is outside managed roots: {target_file}"))
            continue
        asset_plan.append((src, target_file, str(exp_sha or ""),
                           int(exp_size or 0)))
    if result["errors"]:
        return result

    backups_parent = (Path(backup_parent) if backup_parent is not None
                      else root_p / "data" / "backups")
    # Never write into (or under) the backup directory being read, or into
    # any existing backup directory (directly or via a nested subpath).  This
    # is a read-only refusal and must also be caught by dry_run/preflight
    # before any write lock is acquired.
    if _path_within(backups_parent, backup_dir) or \
            mig._inside_existing_backup_dir(backups_parent):
        result["status"] = "refused"
        result["errors"].append(_error(
            "BACKUP_DIR_READ_ONLY",
            "pre-restore backup parent must not be inside the backup directory"))
        return result

    if dry_run:
        result.update({
            "ok": True, "status": "dry_run",
            "assets_to_restore": len(asset_plan),
            "target_exists": target.is_file(),
            "pre_restore_backup_would_be": str(backups_parent),
            "sidecars_present": [p.name for p in _sidecar_paths(target)
                                 if _exists(p)],
        })
        return result

    # Save raw sidecars BEFORE any socket/handle touches the target so a
    # non-empty WAL is never silently discarded by a checkpoint on close.
    presaved = None
    presave_dir = None
    if any(_exists(sp) for sp in _sidecar_paths(target)):
        presave_dir = Path(tempfile.mkdtemp(prefix="lithub-restore-sidecars-"))
        presaved = _save_sidecars(target, presave_dir)

    # ---- offline check before creating anything (after saving sidecars) ----
    unlocked, msg = _check_target_unlocked(target)
    if not unlocked:
        if presave_dir is not None:
            shutil.rmtree(presave_dir, ignore_errors=True)
        result["status"] = "refused"
        result["errors"].append(_error("TARGET_LOCKED", msg))
        return result

    pre_restore = None
    if target.is_file() and target.stat().st_size > 0:
        pre = create_backup(target, root=root_p, backup_dir=backups_parent,
                            label="pre-restore", include_assets=True,
                            allow_real_data=True, cfg=cfg)
        if not pre.get("ok"):
            if presave_dir is not None:
                shutil.rmtree(presave_dir, ignore_errors=True)
            result["status"] = "failed"
            result["errors"].append(_error(
                "PRE_RESTORE_BACKUP_FAILED",
                f"could not back up current target before restore: "
                f"{pre.get('errors')}"))
            result["pre_restore_backup"] = pre
            return result
        pre_restore = pre
        report_dir = Path(pre["backup_dir"])
    else:
        report_dir = backups_parent / ("restore-" + uuid.uuid4().hex[:10])
        report_dir.mkdir(parents=True, exist_ok=False)
    result["pre_restore_backup_path"] = pre_restore["backup_dir"] if pre_restore else None
    result["report_path"] = str(report_dir / "restore-report.json")
    sidecar_dir = report_dir / "source_sidecars"
    sidecar_dir.mkdir(parents=True, exist_ok=True)
    sidecar_info = {}
    if presaved is not None:
        # copy preserved raw sidecars into the new diagnostics directory
        for suffix, meta in presaved.items():
            name = meta.get("name") or ("library.db" + suffix)
            src = Path(meta["saved_as"])
            if _exists(src):
                shutil.copyfile(str(mig._io_path(src)),
                                str(mig._io_path(sidecar_dir / name)))
                sidecar_info[suffix] = {"name": name, "size": meta["size"],
                                        "sha256": meta["sha256"],
                                        "saved_as": str(sidecar_dir / name)}
        if presave_dir is not None:
            shutil.rmtree(presave_dir, ignore_errors=True)
    else:
        sidecar_info = _save_sidecars(target, sidecar_dir)
    result["source_sidecars"] = sidecar_info

    tmp_db = target.with_name(f".restore-{uuid.uuid4().hex[:10]}.tmp")
    replaced_assets: list[tuple[Path, Path | None]] = []
    rollback_dir = report_dir / "restore-rollback"
    db_replaced = False

    def _rollback_restore() -> None:
        failures = []

        def put_back(dst, saved):
            try:
                if saved is None:
                    mig._io_path(dst).unlink(missing_ok=True)
                    if _exists(dst):
                        raise OSError("file still exists")
                    return
                if not _exists(saved):
                    raise FileNotFoundError(saved)
                scratch = dst.with_name(f".rollback-{uuid.uuid4().hex}.tmp")
                _copy_file(saved, scratch)
                if _file_sha(scratch) != _file_sha(saved):
                    raise OSError("rollback copy failed verification")
                os.replace(mig._io_path(scratch), mig._io_path(dst))
                if _file_sha(dst) != _file_sha(saved):
                    raise OSError("rollback target failed verification")
            except Exception as exc:
                failures.append(_error("RESTORE_ROLLBACK_FAILED",
                    f"{dst}: {exc}; saved={saved}"))

        for dst, old_copy in reversed(replaced_assets):
            put_back(dst, old_copy)
        if db_replaced:
            for sp in _sidecar_paths(target):
                put_back(sp, None)
            put_back(target, (Path(pre_restore["backup_dir"]) / "database.db"
                              if pre_restore else None))
        result["rolled_back"] = not failures
        result["rollback_errors"] = failures
        result["errors"].extend(failures)

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy_file(backup_path, tmp_db)
        if _file_sha(tmp_db) != backup_sha:
            raise RuntimeError("staged restore DB sha mismatch")
        # assets: save existing targets for rollback, then replace atomically
        for idx, (src, dst, sha, size) in enumerate(asset_plan):
            old_copy = None
            if _exists(dst):
                old_copy = rollback_dir / "assets" / f"{idx:06d}.bak"
                _copy_file(dst, old_copy)
            dst_tmp = dst.with_name(dst.name + f".restore-{uuid.uuid4().hex[:8]}.tmp")
            _copy_file(src, dst_tmp)
            if sha and _file_sha(dst_tmp) != sha:
                try:
                    mig._io_path(dst_tmp).unlink()
                except OSError:
                    pass
                raise RuntimeError(f"staged asset sha mismatch: {dst}")
            _mkdirs_long(dst.parent)
            os.replace(str(mig._io_path(dst_tmp)), str(mig._io_path(dst)))
            replaced_assets.append((dst, old_copy))
        # replace target DB (sidecars of the old DB were already copied)
        os.replace(str(mig._io_path(tmp_db)), str(mig._io_path(target)))
        db_replaced = True
        for sp in _sidecar_paths(target):
            if _exists(sp):
                mig._io_path(sp).unlink()
        post = verify_library(
            target, root=root_p, cfg=cfg, allow_real_data=True,
            unverified_assets=unbacked_external or None,
            managed_asset_paths={str(e["asset_id"]): str(e["backup_rel"])
                                 for e in entries if e.get("asset_id") and e.get("backup_rel")})
        result["post_verify"] = {
            "ok": post.get("ok"), "status": post.get("status"),
            "errors": post.get("errors")[:20] if post.get("errors") else [],
            "warnings": post.get("warnings")[:20] if post.get("warnings") else [],
            "schema_version": post.get("schema_version"),
            "counts": post.get("counts"),
        }
        digest_mismatch = []
        m_dig = manifest.get("digests") or {}
        p_dig = post.get("digests") or {}
        for k, v in m_dig.items():
            if v and p_dig.get(k) != v:
                digest_mismatch.append(k)
        post_failed = False
        if digest_mismatch:
            result["errors"].append(_error(
                "RESTORE_DIGEST_MISMATCH",
                "post-restore digests differ: " + ", ".join(digest_mismatch)))
            post_failed = True
        if not post.get("ok"):
            result["errors"].append(_error(
                "POST_RESTORE_VERIFY_FAILED",
                "post-restore verification reported errors"))
            post_failed = True
        if post_failed:
            raise _RestorePostVerifyFailed("post-restore verification failed")
        result["restored_assets"] = len(replaced_assets)
        result["restored_db"] = str(target)
        result["ok"] = not result["errors"]
        result["status"] = "completed" if result["ok"] else "failed"
    except _RestorePostVerifyFailed:
        _rollback_restore()
        result["status"] = "failed"
        result["ok"] = False
    except Exception as e:
        _rollback_restore()
        result["errors"].append(_error(
            "RESTORE_FAILED", f"{type(e).__name__}: {e}"))
        result["status"] = "failed"
    finally:
        try:
            if _exists(tmp_db):
                mig._io_path(tmp_db).unlink()
        except OSError:
            pass
    try:
        _write_json(Path(result["report_path"]), result)
    except OSError:
        pass
    return result


# --------------------------------------------------------------- repair

def _repair_plan_from_report(rep: dict) -> dict[str, int]:
    codes = {}
    for e in rep.get("errors", []):
        codes[e.get("code", "")] = codes.get(e.get("code", ""), 0) + 1
    for e in rep.get("warnings", []):
        codes[e.get("code", "")] = codes.get(e.get("code", ""), 0) + 1
    metadata = (codes.get("INDEX_METADATA_DRIFT", 0) +
                codes.get("METADATA_NOT_INDEXED", 0) +
                codes.get("FTS_ROW_MISSING", 0) +
                codes.get("FTS_DUPLICATE", 0))
    body = (codes.get("INDEX_BODY_DRIFT", 0) +
            codes.get("BODY_STATUS_DRIFT", 0) +
            codes.get("BODY_NOT_CONVERGED", 0) +
            codes.get("INDEX_FTS3_DRIFT", 0) +
            codes.get("INDEX_BODY_SHA_DRIFT", 0) +
            codes.get("INDEX_BODY_CHARS_DRIFT", 0) +
            codes.get("INDEX_BODY_SOURCE_KEY_DRIFT", 0) +
            codes.get("FTS3_ROW_MISSING", 0) +
            codes.get("FTS3_DUPLICATE", 0))
    assets = (codes.get("ASSET_INDEX_STATE_MISSING", 0) +
              codes.get("ASSET_INDEX_STATE_MISMATCH", 0) +
              codes.get("ASSET_INDEX_SHA_MISMATCH", 0) +
              codes.get("ASSET_INDEX_NOT_CONVERGED", 0) +
              codes.get("ASSET_STATUS_INCONSISTENT", 0) +
              codes.get("PAPER_INDEX_STATUS_MISSING", 0))
    orphans = codes.get("FTS_ORPHAN", 0) + codes.get("FTS3_ORPHAN", 0)
    return {"metadata": metadata, "body": body, "assets": assets,
            "orphans": orphans}


def _precheck_repair(db_path: Path, root: Path, cfg=None) -> dict:
    """Read-only refusal conditions before opening a writable handle."""
    if not db_path.is_file():
        return {"ok": False, "reason": "DB_NOT_FOUND",
                "message": f"database not found: {db_path}"}
    try:
        with mig._open_precheck(db_path) as conn:
            version = mig._schema_version(conn)
            if version != 2:
                return {"ok": False, "reason": "NOT_SCHEMA_V2",
                        "message": f"repair requires schema v2 (found {version}); "
                                   f"run lithub.migrations.migrate_database explicitly"}
            objs = {r[0]: r[1] for r in conn.execute(
                "SELECT name, type FROM sqlite_master WHERE name IN "
                "('assets','paper_assets','asset_index_state',"
                "'paper_index_status','files','files_legacy')")}
            if objs.get("assets") != "table" or objs.get("paper_assets") != "table" \
                    or objs.get("files") != "view" or objs.get("files_legacy") != "table":
                return {"ok": False, "reason": "SCHEMA_INVALID",
                        "message": "schema v2 objects are incomplete; refusing repair"}
            if objs.get("asset_index_state") != "table" or \
                    objs.get("paper_index_status") != "table":
                return {"ok": False, "reason": "SCHEMA_INVALID",
                        "message": "index state tables are missing; refusing repair"}
            try:
                fts_cols = {r[1] for r in conn.execute("PRAGMA table_info(papers_fts)")}
                required = {"papers_id", "title", "journal", "abstract",
                            "authors_text", "keywords", "notes", "md_body"}
                if not required <= fts_cols:
                    return {"ok": False, "reason": "FTS_SCHEMA_INVALID",
                            "message": "papers_fts schema is not compatible; "
                                       "refusing to drop/recreate FTS tables"}
                fts3 = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='papers_fts3' "
                    "AND type='table'").fetchone()
                if not fts3:
                    return {"ok": False, "reason": "FTS_SCHEMA_INVALID",
                            "message": "papers_fts3 is missing; refusing repair"}
                f3cols = {r[1] for r in conn.execute("PRAGMA table_info(papers_fts3)")}
                if not {"papers_id", "body"} <= f3cols:
                    return {"ok": False, "reason": "FTS_SCHEMA_INVALID",
                            "message": "papers_fts3 schema is not compatible"}
            except sqlite3.DatabaseError as e:
                return {"ok": False, "reason": "FTS_SCHEMA_INVALID",
                        "message": f"cannot inspect FTS tables: {e}"}
    except (sqlite3.DatabaseError, OSError) as e:
        return {"ok": False, "reason": "DB_UNREADABLE",
                "message": f"{type(e).__name__}: {e}"}
    return {"ok": True}


def repair_library(db_path: Path | str | None = None, *,
                   root: Path | str | None = None,
                   actions: list[str] | None = None,
                   apply: bool = False,
                   allow_real_data: bool = False,
                   backup_dir: Path | str | None = None,
                   cfg=None, lease=None) -> dict[str, Any]:
    """Repair derived index state only (default dry-run).

    Only FTS rows, asset_index_state, paper_index_status and file-derived
    availability flags are rebuilt; assets/originals are never deleted and
    user-editable fields are never modified.  ``apply`` always creates a
    pre-repair backup first.
    """
    if db_path is None:
        return {"ok": False, "status": "failed",
                "errors": [_error("DB_REQUIRED", "db_path is required")],
                "warnings": []}
    db_path = Path(db_path)
    if _protected_real(db_path) and not allow_real_data:
        return _refused("repair", db_path)
    root_p = (Path(root) if root is not None
              else mig._infer_root(db_path)).resolve()
    pre = _precheck_repair(db_path, root_p, cfg)
    if not pre.get("ok"):
        status = ("not_found" if pre.get("reason") == "DB_NOT_FOUND"
                  else "refused")
        return {"ok": False, "status": status,
                "errors": [_error(pre["reason"], pre["message"])],
                "warnings": [], "dry_run": not apply}
    before = verify_library(db_path, root=root_p, cfg=cfg, mode="full",
                            allow_real_data=True)
    plan = _repair_plan_from_report(before)
    result: dict[str, Any] = {
        "ok": False, "status": "failed", "dry_run": not apply,
        "checked_at": _now(), "db_path": str(db_path), "root": str(root_p),
        "before": {"ok": before.get("ok"),
                   "index_counts": before.get("index_counts"),
                   "error_count": len(before.get("errors", [])),
                   "warning_count": len(before.get("warnings", []))},
        "planned": plan, "checked": before.get("counts", {}).get("papers", 0),
        "fixed": {"metadata": 0, "body": 0, "assets": 0, "orphans": 0},
        "unchanged": 0, "items": [], "errors": [], "warnings": [],
    }
    if not apply:
        result.update({"ok": True, "status": "dry_run",
                       "after_counts": before.get("index_counts", {}),
                       "planned_errors": before.get("errors", [])[:50],
                       "planned_warnings": before.get("warnings", [])[:50]})
        return result

    # ---- apply: backup first ------------------------------------------------
    backups_parent = (Path(backup_dir) if backup_dir is not None
                      else root_p / "data" / "backups")
    backup = create_backup(db_path, root=root_p, backup_dir=backups_parent,
                           label="pre-repair", include_assets=True,
                           allow_real_data=allow_real_data, cfg=cfg)
    result["backup"] = {
        "ok": backup.get("ok"), "status": backup.get("status"),
        "backup_dir": backup.get("backup_dir"),
        "backup_sha256": backup.get("backup_sha256"),
        "manifest_sha256": backup.get("manifest_sha256"),
        "errors": backup.get("errors"),
    }
    if not backup.get("ok"):
        result["status"] = "failed"
        result["errors"].append(_error(
            "PRE_REPAIR_BACKUP_FAILED",
            "pre-repair backup failed; no repair performed"))
        return result

    from .core import bootstrap as _bootstrap
    from .core.lock import acquire_write_lease
    from .db import Database

    ctx = _bootstrap.current_context()
    own_lease = False
    if lease is None:
        lease = None
        if ctx is not None and ctx.lock is not None and not ctx.lock.released:
            try:
                if Path(ctx.lock.db_path).resolve() == db_path.resolve():
                    lease = ctx.lock
            except OSError:
                lease = None
    if lease is None:
        try:
            lease = acquire_write_lease(root_p, db_path, app_version=__version__)
        except Exception as e:
            return {**result, "ok": False, "status": "lock_busy",
                    "errors": [_error("WRITE_LOCK_HELD", str(e))]}
        own_lease = True
    db = Database.open_write(db_path, lease=lease, root=root_p)
    try:
        _ = db._conn
        if not db.is_v2:
            result["status"] = "refused"
            result["errors"].append(_error(
                "NOT_SCHEMA_V2", "database is not schema v2"))
            return result
        store = db._asset_store_for(cfg=cfg, root=root_p)
        # 1) validate all assets (derived asset_index_state/assets.status only)
        asset_ids = [str(r[0]) for r in db._conn.execute(
            "SELECT asset_id FROM assets ORDER BY asset_id")]
        for aid in asset_ids:
            try:
                r = db.validate_asset(aid, cfg=cfg, root=root_p, fanout=False)
                if r.get("changed"):
                    result["fixed"]["assets"] += 1
                    result["items"].append({
                        "asset_id": aid, "action": "asset_state",
                        "state": r.get("state"), "status": r.get("status")})
            except Exception as e:
                result["errors"].append(_error(
                    "ASSET_VALIDATION_FAILED",
                    f"{type(e).__name__}: {e}", asset_id=aid))
        # 2) delete orphan FTS rows (papers that no longer exist)
        try:
            with db._immediate_tx() as c:
                orphan_ids = [int(r[0]) for r in c.execute(
                    "SELECT DISTINCT papers_id FROM papers_fts WHERE "
                    "papers_id NOT IN (SELECT id FROM papers)")]
                for table in ("papers_fts", "papers_fts3"):
                    cur = c.execute(
                        f"DELETE FROM {table} WHERE papers_id NOT IN "
                        f"(SELECT id FROM papers)")
                    result["fixed"]["orphans"] += int(cur.rowcount)
        except Exception as e:
            result["errors"].append(_error(
                "ORPHAN_FTS_CLEANUP_FAILED", f"{type(e).__name__}: {e}"))
        # 3) per-paper metadata + body rebuild, each in its own transaction
        pids = [int(r[0]) for r in db._conn.execute(
            "SELECT id FROM papers ORDER BY id")]
        for pid in pids:
            try:
                with db._immediate_tx() as c:
                    mres = indexing.reindex_metadata_in_tx(
                        c, pid, touch_status=True)
                    bres = indexing.rebuild_body_in_tx(store, c, pid)
                m_changed = bool(mres.get("changed"))
                b_changed = bool(bres.get("changed"))
                if m_changed:
                    result["fixed"]["metadata"] += 1
                if b_changed:
                    result["fixed"]["body"] += 1
                if not m_changed and not b_changed:
                    result["unchanged"] += 1
                else:
                    result["items"].append({
                        "paper_id": pid,
                        "status": bres.get("status"),
                        "actions": ([k for k, v in (("metadata", m_changed),
                                                    ("body", b_changed)) if v]),
                    })
                for aid in bres.get("triggers") or []:
                    try:
                        db.validate_asset(aid, cfg=cfg, root=root_p, fanout=False)
                    except Exception:
                        pass
            except Exception as e:
                result["errors"].append(_error(
                    "PAPER_REBUILD_FAILED",
                    f"{type(e).__name__}: {e}", paper_id=pid))
        # 4) after state on the same connection (read-only queries)
        after = verify_library_connection(
            db._conn, root=root_p, cfg=cfg, mode="full")
        result["after_counts"] = after.get("index_counts", {})
        result["after"] = {"ok": after.get("ok"),
                           "error_count": len(after.get("errors", [])),
                           "warning_count": len(after.get("warnings", []))}
        after_errors = after.get("errors", [])
        if after_errors:
            result["errors"].extend(after_errors[:100])
        result["warnings"].extend(after.get("warnings", [])[:50])
        result["ok"] = not result["errors"]
        result["status"] = "completed" if result["ok"] else "partial"
    except Exception as e:
        result["errors"].append(_error(
            "REPAIR_FAILED", f"{type(e).__name__}: {e}"))
        result["status"] = "failed"
    finally:
        try:
            db.close()
        except Exception:
            pass
        if own_lease:
            try:
                lease.release()
            except Exception:
                pass
    return result

# Keep the established Python entry points for existing callers.
from .services.external_links import external_assets, relocate_external_assets


def _new_restore_credentials(root: Path, db_path: Path, entries: list[dict]) -> int:
    from .auth import clients, owner, scopes
    from .core.lock import acquire_write_lease
    from .db import Database

    lease = acquire_write_lease(root, db_path)
    db = None
    try:
        db = Database.open_write(db_path, lease=lease, root=root)
        fresh = {role: {"client_id": clients.new_client_id(role), "token": clients.new_token()}
                 for role in owner.OWNER_ROLES}
        encrypted = owner._encrypt_clients(fresh)
        ts = _now()
        with db.tx() as c:
            if db.is_v2:
                for e in entries:
                    if e.get("asset_id") and e.get("backup_rel"):
                        c.execute("UPDATE assets SET storage_rel=? WHERE asset_id=?",
                                  (e["backup_rel"], e["asset_id"]))
            revoked = c.execute("UPDATE api_clients SET revoked_at=? WHERE revoked_at IS NULL",
                                (ts,)).rowcount
            for role, entry in fresh.items():
                name = "桌面 app 所有者凭据" if role == "desktop_owner" else "CLI 所有者凭据"
                c.execute("INSERT INTO api_clients(client_id,name,token_hash,scopes,"
                          "credential_type,created_at) VALUES(?,?,?,?,?,?)",
                          (entry["client_id"], name, clients.token_hash(entry["token"]),
                           json.dumps(list(scopes.OWNER_SCOPES)), role, ts))
            owner._atomic_write(owner.credential_path(root), encrypted)
        return revoked
    finally:
        try:
            if db is not None:
                db.close()
        finally:
            lease.release()


def restore_to_new(backup, root) -> dict[str, Any]:
    """Install a verified backup and fresh owner credentials into an empty root."""
    target = Path(root).resolve()
    db_rel = Path("data") / "library.db"
    result = {"ok": False, "root": str(target), "db_path": None,
              "revoked_clients": False, "external_not_copied": [], "errors": []}
    stage = None
    removed_empty_target = False
    try:
        if target.exists() and (not target.is_dir() or any(target.iterdir())):
            result["errors"].append(_error("TARGET_NOT_EMPTY", "restore target must be an empty directory"))
            return result
        if _protected_real(target / db_rel) or _path_within(target, Path(backup).resolve()):
            result["errors"].append(_error("RESTORE_TARGET_REFUSED", "unsafe restore target"))
            return result
        target.parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix=".lithub-restore-", dir=target.parent))
        restored = restore_backup(backup, target_db=stage / db_rel, root=stage,
                                  mode="db+assets", allow_real_data=True)
        if not restored["ok"]:
            result["errors"].extend(restored["errors"])
            result["warnings"] = restored.get("warnings", [])
            post = restored.get("post_verify") or {}
            result["errors"].extend(post.get("errors", []))
            return result
        manifest = _read_json(Path(backup) / "manifest.json")
        entries, errors = _load_inventory(Path(backup), manifest, v2_required=False)
        if errors:
            result["errors"].extend(errors)
            return result
        result["external_not_copied"] = [str(e["asset_id"]) for e in entries
                                         if e.get("managed") is False and e.get("asset_id")]
        revoked = _new_restore_credentials(stage, stage / db_rel, entries)
        if target.exists():
            target.rmdir()
            removed_empty_target = True
        stage.rename(target)
        stage = None
        result.update(ok=True, db_path=str(target / db_rel),
                      revoked_clients=True, revoked_client_count=revoked)
    except Exception as exc:
        result["errors"].append(_error("RESTORE_NEW_FAILED", f"{type(exc).__name__}: {exc}"))
        if removed_empty_target:
            try:
                target.mkdir(exist_ok=True)
            except OSError as error:
                result["errors"].append(_error("RESTORE_ROLLBACK_FAILED", str(error)))
    finally:
        if stage is not None:
            try:
                shutil.rmtree(stage)
            except OSError as error:
                result["errors"].append(_error("RESTORE_ROLLBACK_FAILED", str(error)))
    return result
