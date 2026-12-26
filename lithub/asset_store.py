"""AssetStore: the single write path for literature content in schema v2.

Rules (2.0-a.1):

* assets are immutable content objects (sha256 + size); there is no global
  ``(sha256, kind)`` uniqueness and AssetStore never silently reuses an asset
  by hash across the library - only an explicit ``reuse_asset_id`` reuses one;
* replacing content creates a NEW asset and a NEW ``paper_assets`` link and
  demotes the old link (``role='previous'``/``status='superseded'``); the old
  asset, origins, components and file on disk are kept;
* new files are written under ``data/library/{asset_id}.pdf`` /
  ``data/mineru/{asset_id}.md`` / ``data/mineru/{asset_id}_images/`` using
  exclusive creation; existing files are referenced in place;
* every content-changing operation records an idempotent ``asset_operations``
  row keyed by ``(caller_id, operation_type, idempotency_key)``; replaying the
  same key + fingerprint returns the stored result, a different fingerprint
  raises a 409 conflict;
* relative paths go through :mod:`lithub.pathnorm` (NFC, POSIX cases,
  Windows reserved names, ``path_key`` collision checks, long-path helpers).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from . import indexing, pathnorm
from .db import Database

FTS_MD_LIMIT = 400_000
_KINDS = ("pdf", "md", "image", "layout", "source_name", "other")
_ROLES = ("primary", "supplement", "chapter", "previous", "other")
_LINK_STATUSES = ("indexed", "duplicate", "ignored", "superseded")
_ASSET_STATUSES = ("available", "missing", "error")

_IMAGE_MD_RE = re.compile(r"!\[([^\]]*)\]\(\s*(<[^>]*>|[^)\s]+)(?:\s+[\"'][^)]*[\"'])?\s*\)")


class AssetStoreError(RuntimeError):
    status_code = 400
    code = "asset_store_error"

    def __init__(self, message: str = "", *, status_code: int | None = None,
                 code: str | None = None):
        super().__init__(message)
        if status_code is not None:
            self.status_code = int(status_code)
        if code is not None:
            self.code = code


class AssetStoreNotFound(AssetStoreError):
    status_code = 404
    code = "asset_not_found"


class AssetConflict(AssetStoreError):
    status_code = 409
    code = "asset_conflict"


class AssetIdempotencyConflict(AssetConflict):
    code = "idempotency_conflict"


class AssetValidationError(AssetStoreError, ValueError):
    status_code = 422
    code = "asset_validation_error"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def fingerprint(payload: Any) -> str:
    """Stable SHA-256 over the canonical JSON representation of inputs."""
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _io_path(path: Path | str) -> Path:
    p = Path(str(path))
    if str(p).startswith("\\\\?\\"):
        return p
    if len(str(p)) > pathnorm.LONG_THRESHOLD:
        return Path(pathnorm.add_long_prefix(str(p)))
    return p


def _read_bytes(path: Path | str) -> bytes:
    p = _io_path(path)
    with p.open("rb") as f:
        return f.read()


def _sha256_file(path: Path | str) -> str:
    h = hashlib.sha256()
    p = _io_path(path)
    with p.open("rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _file_meta(path: Path | str, data: bytes | None = None) -> tuple[str, int]:
    if data is not None:
        return _sha256_bytes(data), len(data)
    p = _io_path(path)
    return _sha256_file(p), p.stat().st_size


def active_state_token(db: Database, paper_id: int,
                       kind: str | None = None) -> str:
    """Short stable digest of the paper's active links (optionally one kind).

    Used to tag retries of content-derived idempotency keys (sha/zip hashes):
    reverting content A -> B -> A repeats the old A key, so replaying an old
    operation row must notice the result link is no longer active.
    """
    sql = ("SELECT pa.link_id, pa.asset_id, a.kind, a.sha256, pa.role "
           "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
           "WHERE pa.paper_id=? AND pa.status<>'superseded'")
    args: list[Any] = [int(paper_id)]
    if kind is not None:
        sql += " AND a.kind=?"
        args.append(kind)
    sql += " ORDER BY pa.link_id"
    rows = db._conn.execute(sql, args).fetchall()
    raw = "|".join(
        f"{r[0]}:{r[1]}:{r[2]}:{r[3]}:{r[4]}" for r in rows) or "none"
    return _sha256_bytes(raw.encode("utf-8"))[:16]


def link_is_active(db: Database, paper_id: int, link_id) -> bool:
    if link_id is None:
        return False
    try:
        lid = int(link_id)
    except (TypeError, ValueError):
        return False
    row = db._conn.execute(
        "SELECT 1 FROM paper_assets WHERE link_id=? AND paper_id=? "
        "AND status<>'superseded'", (lid, int(paper_id))).fetchone()
    return bool(row)


def result_is_stale(db: Database, paper_id: int, result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    link_id = result.get("link_id")
    if link_id is None:
        return False
    return not link_is_active(db, paper_id, link_id)


def state_aware_call(db: Database, paper_id: int, kind: str, base_key: str,
                     call) -> dict:
    """Run a content-derived-key operation, following stale replays.

    Callers that synthesise keys from content (sha256, zip hash) repeat the
    same key when content reverts A -> B -> A.  Replaying the old operation
    row then points at a link that has since been superseded.  Follow the
    chain of replay results with deterministic ``:retry:<marker>`` keys (one
    marker per superseded result) until the returned link is active again;
    the same marker key is replayed on a later identical call, so repeated
    calls stay idempotent and do not create duplicate assets.
    """
    res = call(base_key)
    seen: set[str] = set()
    for _ in range(8):
        if not result_is_stale(db, paper_id, res):
            return res
        marker = str(res.get("asset_id") or res.get("link_id") or "none")
        retry_key = f"{base_key}:retry:{marker}"
        if retry_key in seen:
            raise AssetConflict(
                f"stale idempotent replay did not converge for {base_key}")
        seen.add(retry_key)
        res = call(retry_key)
    if not result_is_stale(db, paper_id, res):
        return res
    raise AssetConflict(
        f"stale idempotent replay did not converge for {base_key}")


class _OpContext:
    def __init__(self) -> None:
        self.created_files: list[Path] = []
        self.created_dirs: list[Path] = []

    def cleanup(self) -> None:
        for p in reversed(self.created_files):
            try:
                _io_path(p).unlink(missing_ok=True)
            except OSError:
                pass
        for d in reversed(self.created_dirs):
            try:
                Path(str(d)).rmdir()
            except OSError:
                pass


class AssetStore:
    def __init__(self, cfg=None, db: Database | None = None, *, root=None):
        # Convenience: AssetStore(db=db, root=tmp_path) or AssetStore(cfg, db);
        # tolerate the reversed (db, cfg) order too.
        if isinstance(cfg, Database):
            if db is None or not isinstance(db, Database):
                cfg, db = db, cfg
            else:
                cfg, db = None, cfg
        if db is None or not isinstance(db, Database):
            raise TypeError("AssetStore requires a Database instance: "
                            "AssetStore(cfg, db)")
        self.cfg = cfg if hasattr(cfg, "root") else None
        self.db = db
        if root is None and self.cfg is not None:
            root = self.cfg.root
        elif root is None and cfg is not None and not hasattr(cfg, "root"):
            root = cfg
        self.root: Path | None = Path(root).resolve() if root is not None else None
        self._deferred_triggers: list[str] = []

    # ------------------------------------------------------------------ util
    @property
    def is_v2(self) -> bool:
        return bool(getattr(self.db, "is_v2", False))

    def _require_v2(self) -> None:
        if not self.is_v2:
            raise AssetStoreError(
                "database is not schema v2; run lithub.migrations.migrate_database "
                "explicitly (with backup) before using AssetStore",
                status_code=409)

    def _require_root(self) -> Path:
        if self.root is None:
            raise AssetStoreError("AssetStore root is required to write new assets")
        return self.root

    def _abs_record(self, p: Path) -> str:
        """Absolute path stored in origin_path/display: long-prefixed if long."""
        p = Path(p)
        s = str(p)
        if not p.is_absolute():
            s = str((self._require_root() / p).resolve())
        if not s.startswith("\\\\?\\") and len(s) > pathnorm.LONG_THRESHOLD:
            s = pathnorm.add_long_prefix(s)
        return s

    def _storage_rel(self, p: Path) -> str:
        root = self._require_root()
        s = pathnorm.strip_long_prefix(str(p))
        r = pathnorm.strip_long_prefix(str(root))
        try:
            return Path(s).relative_to(Path(r)).as_posix()
        except (ValueError, OSError):
            sc = Path(s).as_posix().casefold().rstrip("/")
            rc = Path(r).as_posix().casefold().rstrip("/")
            if sc == rc:
                return "."
            if sc.startswith(rc + "/"):
                return Path(s).as_posix()[len(rc) + 1:]
            return s

    def resolve_asset_path(self, asset_or_id: dict | sqlite3.Row | str,
                           *, mapped: bool = True) -> Path | None:
        """Locate the existing file of an asset without modifying anything."""
        if isinstance(asset_or_id, str):
            row = self.db._conn.execute(
                "SELECT * FROM assets WHERE asset_id=?", (asset_or_id,)).fetchone()
            if not row:
                return None
            asset = dict(row)
        elif isinstance(asset_or_id, sqlite3.Row):
            asset = dict(asset_or_id)
        else:
            asset = dict(asset_or_id)
        candidates: list[Path] = []
        sr = asset.get("storage_rel")
        if sr:
            p = Path(str(sr))
            if not p.is_absolute() and self.root is not None:
                p = self.root / p
            candidates.append(p)
        op = asset.get("origin_path")
        if op:
            candidates.append(Path(str(op)))
            if mapped and self.cfg is not None:
                try:
                    candidates.append(self.cfg.map_path(str(op)))
                except Exception:
                    pass
        for p in candidates:
            try:
                if _io_path(p).is_file():
                    return p
            except OSError:
                continue
        return None

    # ----------------------------------------------------------- operation log
    def _run_deferred_triggers(self) -> None:
        """Validate assets whose read/verification failed during body builds.

        Runs after the operation transaction commits; validation updates
        asset_index_state/status and fans out to every related paper.
        """
        triggers = list(dict.fromkeys(self._deferred_triggers))
        self._deferred_triggers = []
        for aid in triggers:
            try:
                self.db.validate_asset(aid, cfg=self.cfg, root=self.root,
                                       fanout=True)
            except Exception:
                pass

    def _op(self, caller_id: str, operation_type: str, idempotency_key: str,
            payload: Any, fn) -> dict:
        self._deferred_triggers = []
        try:
            result = self._op_core(caller_id, operation_type, idempotency_key,
                                   payload, fn)
        except BaseException:
            self._deferred_triggers = []
            raise
        self._run_deferred_triggers()
        return result

    def _op_core(self, caller_id: str, operation_type: str, idempotency_key: str,
                 payload: Any, fn) -> dict:
        self._require_v2()
        if not idempotency_key or not str(idempotency_key).strip():
            raise AssetValidationError("idempotency_key is required")
        key = str(idempotency_key).strip()
        caller = str(caller_id or "")
        fp = fingerprint(payload)

        def _lookup(c: sqlite3.Connection) -> dict | None:
            row = c.execute(
                "SELECT fingerprint, result_json FROM asset_operations "
                "WHERE caller_id=? AND operation_type=? AND idempotency_key=?",
                (caller, operation_type, key)).fetchone()
            if not row:
                return None
            if row["fingerprint"] != fp:
                raise AssetIdempotencyConflict(
                    f"idempotency key {key!r} was already used with a "
                    f"different request fingerprint for {operation_type}")
            try:
                return json.loads(row["result_json"] or "{}")
            except json.JSONDecodeError:
                return {}

        ctx = _OpContext()
        try:
            with self.db.tx() as c:
                existing = _lookup(c)
                if existing is not None:
                    return existing
                result = fn(c, ctx)
                if not isinstance(result, dict):
                    raise AssetStoreError("operation returned no result")
                c.execute(
                    "INSERT INTO asset_operations(caller_id, operation_type, "
                    "idempotency_key, fingerprint, asset_id, link_id, status, "
                    "result_json, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (caller, operation_type, key, fp,
                     result.get("asset_id"), result.get("link_id"), "done",
                     canonical_json(result), _now()))
                return result
        except AssetStoreError:
            ctx.cleanup()
            raise
        except sqlite3.IntegrityError as e:
            ctx.cleanup()
            # Concurrent same-key writer may have won the unique constraint.
            try:
                with self.db.tx() as c2:
                    existing = _lookup(c2)
                    if existing is not None:
                        return existing
            except AssetStoreError:
                raise
            raise AssetConflict(f"asset operation integrity conflict: {e}") from e
        except Exception:
            ctx.cleanup()
            raise

    # ------------------------------------------------------------- low level
    def _new_asset_id(self) -> str:
        return "a_" + uuid.uuid4().hex

    def _next_link_id(self, c: sqlite3.Connection) -> int:
        max_legacy = 0
        try:
            row = c.execute("SELECT COALESCE(MAX(id),0) FROM files_legacy").fetchone()
            max_legacy = int(row[0]) if row else 0
        except sqlite3.OperationalError:
            max_legacy = 0
        row2 = c.execute(
            "SELECT COALESCE(MAX(link_id),0) FROM paper_assets").fetchone()
        return max(max_legacy, int(row2[0] if row2 else 0)) + 1

    def _ensure_paper(self, c: sqlite3.Connection, paper_id: int | None,
                      *, folder: str | None = None,
                      import_root: str = "asset-store") -> int:
        if paper_id is not None:
            row = c.execute("SELECT id FROM papers WHERE id=?", (int(paper_id),)).fetchone()
            if not row:
                raise AssetStoreNotFound(f"paper {paper_id} not found")
            return int(paper_id)
        if not folder:
            raise AssetValidationError("paper_id or folder is required")
        ts = _now()
        row = c.execute(
            "SELECT id FROM papers WHERE import_root=? AND folder=?",
            (import_root, folder)).fetchone()
        if row:
            indexing.ensure_paper_index_row(c, int(row["id"]))
            return int(row["id"])
        cur = c.execute(
            "INSERT INTO papers(import_root, folder, created_at, updated_at) "
            "VALUES(?,?,?,?)", (import_root, folder, ts, ts))
        pid = int(cur.lastrowid)
        indexing.ensure_paper_index_row(c, pid, ts=ts)
        return pid

    def _add_origin(self, c: sqlite3.Connection, asset_id: str, kind: str,
                    raw: str, *, primary: bool = False, active: bool = True,
                    ts: str | None = None) -> None:
        if not raw:
            return
        norm = pathnorm.normalize_abs_path(raw) or str(raw).casefold()
        c.execute(
            "INSERT INTO asset_origins(asset_id, origin_kind, path_raw, path_norm, "
            "is_primary, active, created_at) VALUES(?,?,?,?,?,?,?) "
            "ON CONFLICT(asset_id, origin_kind, path_norm) DO NOTHING",
            (asset_id, kind, str(raw), norm, 1 if primary else 0,
             1 if active else 0, ts or _now()))

    def _insert_asset(self, c: sqlite3.Connection, *, asset_id: str, sha256: str,
                      kind: str, size: int, storage_rel: str, origin_path: str,
                      source: str, status: str = "available",
                      created_at: str | None = None, mtime: str = "",
                      origin_kind: str = "managed",
                      origin_raw: str | None = None) -> str:
        if kind not in _KINDS:
            raise AssetValidationError(f"invalid asset kind {kind!r}")
        if status not in _ASSET_STATUSES:
            raise AssetValidationError(f"invalid asset status {status!r}")
        ts = created_at or _now()
        c.execute(
            "INSERT INTO assets(asset_id, sha256, kind, size, storage_rel, "
            "origin_path, source, status, created_at, updated_at, mtime) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (asset_id, sha256, kind, int(size), storage_rel, origin_path,
             source, status, ts, ts, mtime))
        self._add_origin(c, asset_id, origin_kind, origin_raw or origin_path,
                         primary=True, ts=ts)
        indexing.init_asset_index_state_in_tx(
            c, asset_id, kind=kind, status=status, sha256=sha256,
            verified=(status == "available"), ts=ts)
        return asset_id

    def _get_asset(self, c: sqlite3.Connection, asset_id: str) -> sqlite3.Row:
        row = c.execute("SELECT * FROM assets WHERE asset_id=?",
                        (asset_id,)).fetchone()
        if not row:
            raise AssetStoreNotFound(f"asset {asset_id} not found")
        return row

    def _reusable_asset(self, c: sqlite3.Connection, reuse_asset_id: str,
                        *, kind: str, sha256: str, size: int) -> sqlite3.Row:
        row = self._get_asset(c, reuse_asset_id)
        if row["kind"] != kind or row["sha256"] != sha256 or int(row["size"]) != int(size):
            raise AssetConflict(
                f"cannot reuse asset {reuse_asset_id}: content/kind mismatch "
                f"(existing kind={row['kind']} sha={row['sha256'][:12]} size={row['size']}; "
                f"requested kind={kind} sha={sha256[:12]} size={size})")
        return row

    def _insert_link(self, c: sqlite3.Connection, *, paper_id: int, asset_id: str,
                     role: str, search_enabled: bool, status: str = "indexed",
                     rel_path: str = "", legacy_file_id: int | None = None,
                     created_at: str | None = None,
                     link_id: int | None = None) -> int:
        if role not in _ROLES:
            raise AssetValidationError(f"invalid link role {role!r}")
        if status not in _LINK_STATUSES:
            raise AssetValidationError(f"invalid link status {status!r}")
        if rel_path:
            try:
                rel_path = pathnorm.normalize_rel_path(rel_path, label="rel_path")
            except pathnorm.PathValidationError as e:
                raise AssetValidationError(str(e)) from e
        if not c.execute("SELECT 1 FROM papers WHERE id=?", (paper_id,)).fetchone():
            raise AssetStoreNotFound(f"paper {paper_id} not found")
        if not c.execute("SELECT 1 FROM assets WHERE asset_id=?", (asset_id,)).fetchone():
            raise AssetStoreNotFound(f"asset {asset_id} not found")
        lid = link_id if link_id is not None else self._next_link_id(c)
        c.execute(
            "INSERT INTO paper_assets(link_id, legacy_file_id, paper_id, asset_id, "
            "role, search_enabled, status, rel_path, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (lid, legacy_file_id, paper_id, asset_id, role,
             1 if search_enabled else 0, status, rel_path,
             created_at or _now()))
        return lid

    def _active_links(self, c: sqlite3.Connection, paper_id: int, *,
                      kind: str | None = None) -> list[sqlite3.Row]:
        sql = ("SELECT pa.*, a.kind AS asset_kind, a.sha256, a.size, "
               "a.storage_rel, a.origin_path, a.status AS asset_status "
               "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
               "WHERE pa.paper_id=? AND pa.status<>'superseded'")
        args: list[Any] = [paper_id]
        if kind:
            sql += " AND a.kind=?"
            args.append(kind)
        sql += " ORDER BY CASE pa.role WHEN 'primary' THEN 0 " \
               "WHEN 'supplement' THEN 1 ELSE 2 END, pa.link_id"
        return c.execute(sql, args).fetchall()

    def _demote_link(self, c: sqlite3.Connection, link_id: int) -> None:
        row = c.execute(
            "SELECT pa.paper_id, a.kind FROM paper_assets pa JOIN assets a "
            "ON a.asset_id=pa.asset_id WHERE pa.link_id=?",
            (link_id,)).fetchone()
        c.execute(
            "UPDATE paper_assets SET role='previous', status='superseded', "
            "search_enabled=0 WHERE link_id=?", (link_id,))
        if row and row["kind"] == "md":
            indexing.mark_body_stale_in_tx(c, int(row["paper_id"]))

    def _demote_primary(self, c: sqlite3.Connection, paper_id: int, kind: str,
                        *, except_link_id: int | None = None) -> list[int]:
        ids = []
        rows = c.execute(
            "SELECT pa.link_id FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.paper_id=? AND a.kind=? AND pa.role='primary' "
            "AND pa.status<>'superseded'", (paper_id, kind)).fetchall()
        for r in rows:
            lid = int(r["link_id"])
            if lid == except_link_id:
                continue
            self._demote_link(c, lid)
            ids.append(lid)
        return ids

    def _demote_same_path(self, c: sqlite3.Connection, paper_id: int, kind: str,
                          rel_path: str, *, except_link_id: int | None = None) -> list[int]:
        ids = []
        key = pathnorm.path_key(rel_path)
        rows = c.execute(
            "SELECT pa.link_id, pa.rel_path FROM paper_assets pa JOIN assets a "
            "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind=? "
            "AND pa.status<>'superseded'", (paper_id, kind)).fetchall()
        for r in rows:
            lid = int(r["link_id"])
            if lid == except_link_id:
                continue
            try:
                rp_key = pathnorm.path_key(pathnorm.normalize_rel_path(r["rel_path"]))
            except Exception:
                rp_key = pathnorm.path_key(str(r["rel_path"] or ""))
            if rp_key == key:
                self._demote_link(c, lid)
                ids.append(lid)
        return ids

    def _refresh_statuses(self, c: sqlite3.Connection, paper_id: int,
                          kinds: tuple[str, ...] | None = None) -> None:
        """Recompute paper pdf/md_status from active links.

        Only the content kind touched by the operation is refreshed so a PDF
        download never clears an independently tracked Markdown status (and
        vice versa) - the two status columns remain independent like before.
        """
        kinds = kinds or ("pdf", "md")

        def has(kind: str) -> bool:
            return bool(c.execute(
                "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                "WHERE pa.paper_id=? AND a.kind=? AND pa.status<>'superseded' LIMIT 1",
                (paper_id, kind)).fetchone())
        if "pdf" in kinds:
            c.execute("UPDATE papers SET pdf_status=?, updated_at=? WHERE id=?",
                      ("available" if has("pdf") else "missing", _now(), paper_id))
        if "md" in kinds:
            c.execute("UPDATE papers SET md_status=?, updated_at=? WHERE id=?",
                      ("available" if has("md") else "missing", _now(), paper_id))

    def _reindex_body(self, c: sqlite3.Connection, paper_id: int) -> str:
        """Rebuild the paper body through the index state machine.

        Consumes only asset_index_state='indexed' Markdown assets, verifies
        their bytes, atomically replaces FTS rows on success and preserves the
        previous body + records stale/error on failure.
        """
        res = indexing.rebuild_body_in_tx(self, c, paper_id)
        for aid in res.get("triggers") or []:
            if aid not in self._deferred_triggers:
                self._deferred_triggers.append(aid)
        return res.get("body", "")

    def _attach_components(self, c: sqlite3.Connection, paper_id: int) -> None:
        """Keep target MD asset ↔ image/layout/source/other components in sync
        for externally observed papers (the primary MD asset is the parent)."""
        md = c.execute(
            "SELECT pa.asset_id FROM paper_assets pa JOIN assets a "
            "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind='md' "
            "AND pa.role='primary' AND pa.status<>'superseded' "
            "ORDER BY pa.link_id LIMIT 1", (paper_id,)).fetchone()
        if not md:
            return
        parent = str(md["asset_id"])
        children = c.execute(
            "SELECT pa.asset_id, pa.rel_path, a.kind FROM paper_assets pa "
            "JOIN assets a ON a.asset_id=pa.asset_id WHERE pa.paper_id=? "
            "AND pa.status<>'superseded' AND a.kind NOT IN ('pdf','md') "
            "ORDER BY pa.link_id", (paper_id,)).fetchall()
        for row in children:
            kind = str(row["kind"])
            relation = kind if kind in ("image", "layout", "source_name") else "other"
            try:
                rel = pathnorm.normalize_rel_path(row["rel_path"],
                                                   label="component path")
            except pathnorm.PathValidationError:
                continue
            key = pathnorm.path_key(rel)
            existing = c.execute(
                "SELECT relative_path FROM asset_components WHERE parent_asset_id=? "
                "AND relation=? AND path_key=?", (parent, relation, key)).fetchone()
            if existing:
                if existing["relative_path"] != rel:
                    raise AssetConflict(
                        f"component path collision: {existing['relative_path']!r} "
                        f"vs {rel!r}")
                continue
            cur_ord = c.execute(
                "SELECT COALESCE(MAX(ordinal), -1) FROM asset_components "
                "WHERE parent_asset_id=? AND relation=?", (parent, relation)).fetchone()[0]
            try:
                c.execute(
                    "INSERT INTO asset_components(parent_asset_id, child_asset_id, "
                    "relation, ordinal, relative_path, path_key, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (parent, row["asset_id"], relation, int(cur_ord) + 1, rel,
                     key, _now()))
            except sqlite3.IntegrityError as e:
                raise AssetConflict(
                    f"component path collision for {rel!r}: {e}") from e

    # --------------------------------------------------------- file creation
    def _ensure_dir(self, d: Path, ctx: _OpContext) -> None:
        if len(str(d)) > pathnorm.LONG_THRESHOLD:
            lp = Path(pathnorm.add_long_prefix(str(d)))
        else:
            lp = d
        missing = []
        cur = lp
        while not cur.exists() and len(str(cur)) >= len(str(d.anchor)):
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        for m in reversed(missing):
            m.mkdir(exist_ok=True)
            ctx.created_dirs.append(m)

    def _write_exclusive(self, dst: Path, *, data: bytes | None = None,
                         source_path: Path | str | None = None,
                         expected_sha: str | None = None,
                         expected_size: int | None = None,
                         ctx: _OpContext) -> tuple[str, int]:
        """Stage in the same directory, verify, then create ``dst`` exclusively.

        Never opens an existing destination for writing: if it exists the
        operation fails with a conflict and the old file is untouched.
        """
        root = self._require_root()
        pathnorm.ensure_within(root, dst)
        self._ensure_dir(dst.parent, ctx)
        if _io_path(dst).exists():
            raise AssetConflict(f"refusing to overwrite existing asset file: {dst}")
        fd, tmp_name = tempfile.mkstemp(
            prefix=".staging-", suffix=".part",
            dir=str(dst.parent) if len(str(dst.parent)) <= pathnorm.LONG_THRESHOLD
            else str(Path(pathnorm.add_long_prefix(str(dst.parent)))))
        tmp = Path(tmp_name)
        try:
            h = hashlib.sha256()
            total = 0
            with os.fdopen(fd, "wb") as out:
                if data is not None:
                    chunks = [data]
                else:
                    src = _io_path(source_path)
                    def gen():
                        with src.open("rb") as f:
                            while True:
                                b = f.read(1 << 20)
                                if not b:
                                    return
                                yield b
                    chunks = gen()
                for chunk in chunks:
                    out.write(chunk)
                    h.update(chunk)
                    total += len(chunk)
                out.flush()
                os.fsync(out.fileno())
            sha, size = h.hexdigest(), total
            if expected_sha is not None and sha != expected_sha:
                raise AssetConflict(
                    f"content sha mismatch while staging: {sha} != {expected_sha}")
            if expected_size is not None and size != int(expected_size):
                raise AssetConflict(
                    f"content size mismatch while staging: {size} != {expected_size}")
            # Exclusive destination creation: O_EXCL fails if another writer or
            # previous asset created the path in the meantime.
            dst_io = _io_path(dst)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
            try:
                fd2 = os.open(str(dst_io), flags, 0o666)
            except FileExistsError as e:
                raise AssetConflict(
                    f"refusing to overwrite existing asset file: {dst}") from e
            ctx.created_files.append(dst)
            try:
                with os.fdopen(fd2, "wb") as out2, tmp.open("rb") as inp:
                    while True:
                        b = inp.read(1 << 20)
                        if not b:
                            break
                        out2.write(b)
                    out2.flush()
                    os.fsync(out2.fileno())
            except BaseException:
                raise
            # verify the installed copy before returning
            if _sha256_file(dst_io) != sha:
                raise AssetStoreError(f"staged copy verification failed: {dst}")
            return sha, size
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def managed_asset_path(self, asset) -> Path | None:
        """Return the declared managed path, without falling back to an original."""
        storage = asset["storage_rel"]
        if not storage:
            return None
        root = self._require_root()
        try:
            rel = pathnorm.normalize_rel_path(storage, label="managed storage")
            parts = rel.split("/")
            if len(parts) < 3 or parts[:2] not in (
                    ["data", "library"], ["data", "mineru"]):
                return None
            path = root / rel
            pathnorm.ensure_within(root, path)
            pathnorm.ensure_within(root / parts[0] / parts[1], path)
            return path
        except pathnorm.PathValidationError:
            return None

    def adopt_paper_assets(self, paper_id: int) -> dict:
        """Copy the recorded bytes without replacing links or their provenance."""
        self._require_v2()
        result = {"paper_id": paper_id, "pdf": None, "md": None,
                  "images_copied": 0, "components_copied": 0, "errors": []}
        ctx = _OpContext()
        try:
            with self.db.tx() as c:
                rows = c.execute(
                    "WITH RECURSIVE linked(id) AS ("
                    "SELECT asset_id FROM paper_assets WHERE paper_id=? "
                    "AND status<>'superseded' UNION "
                    "SELECT ac.child_asset_id FROM asset_components ac "
                    "JOIN linked l ON l.id=ac.parent_asset_id) "
                    "SELECT a.* FROM assets a JOIN linked l ON l.id=a.asset_id "
                    "ORDER BY a.asset_id", (paper_id,)).fetchall()
                for asset in rows:
                    aid, kind = asset["asset_id"], asset["kind"]
                    declared = self.managed_asset_path(asset)
                    if declared is not None and _io_path(declared).is_file():
                        if _file_meta(declared) != (asset["sha256"], asset["size"]):
                            raise AssetConflict(f"managed copy differs from record: {declared}")
                        if kind in ("pdf", "md") and result[kind] is None:
                            result[kind] = "skipped_same"
                        continue
                    src = self.resolve_asset_path(asset)
                    if src is None:
                        raise FileNotFoundError(f"{kind} {aid}: source missing")
                    if declared is None:
                        if kind in ("pdf", "md"):
                            declared = self._new_storage_path(kind, self._new_asset_id())
                        else:
                            declared = (self._require_root() / "data" / "mineru"
                                        / ".components" / self._new_asset_id() / src.name)
                    self._write_exclusive(
                        declared, source_path=src, expected_sha=asset["sha256"],
                        expected_size=asset["size"], ctx=ctx)
                    c.execute("UPDATE assets SET storage_rel=?, updated_at=? WHERE asset_id=?",
                              (self._storage_rel(declared), _now(), aid))
                    if kind in ("pdf", "md"):
                        result[kind] = "copied"
                    else:
                        result["components_copied"] += 1
                        result["images_copied"] += kind == "image"
        except BaseException:
            ctx.cleanup()
            raise
        return result

    def _new_storage_path(self, kind: str, asset_id: str) -> Path:
        root = self._require_root()
        if kind == "md":
            return root / "data" / "mineru" / f"{asset_id}.md"
        if kind == "pdf":
            return root / "data" / "library" / f"{asset_id}.pdf"
        # generic child asset file; normally images use a parent-derived dir
        ext = ".bin"
        return root / "data" / "mineru" / f"{asset_id}{ext}"

    # --------------------------------------------------------- common create
    def _ingest_new_content(self, c: sqlite3.Connection, ctx: _OpContext, *,
                            paper_id: int, kind: str, sha256: str, size: int,
                            source: str, data: bytes | None,
                            source_path: Path | str | None,
                            filename: str | None,
                            reuse_asset_id: str | None,
                            replace: bool,
                            role: str | None = None,
                            search_enabled: bool | None = None,
                            source_ref: str = "",
                            source_origin_kind: str = "source") -> dict:
        if kind not in ("pdf", "md"):
            raise AssetValidationError("content ingestion supports pdf/md")
        root = self._require_root()
        reused_row = None
        if reuse_asset_id:
            reused_row = self._reusable_asset(c, reuse_asset_id, kind=kind,
                                              sha256=sha256, size=size)
            asset_id = str(reused_row["asset_id"])
            if data is not None or source_path:
                # add an origin for traceability without touching the file
                raw = source_ref or (str(source_path) if source_path else "")
                if raw:
                    self._add_origin(c, asset_id, source_origin_kind, raw,
                                     primary=False)
            path_obj = self.resolve_asset_path(dict(reused_row)) or Path(
                str(reused_row["storage_rel"]) if reused_row["storage_rel"]
                else str(reused_row["origin_path"]))
            storage_rel = str(reused_row["storage_rel"] or "")
            origin_path = str(reused_row["origin_path"])
            created = False
        else:
            asset_id = self._new_asset_id()
            dst = self._new_storage_path(kind, asset_id)
            sha, size = self._write_exclusive(
                dst, data=data, source_path=source_path,
                expected_sha=sha256, expected_size=size, ctx=ctx)
            storage_rel = self._storage_rel(dst)
            origin_path = self._abs_record(dst)
            self._insert_asset(
                c, asset_id=asset_id, sha256=sha, kind=kind, size=size,
                storage_rel=storage_rel, origin_path=origin_path,
                source=source, status="available",
                origin_kind="managed", origin_raw=origin_path)
            if source_ref or source_path:
                raw = source_ref or str(source_path)
                self._add_origin(c, asset_id, source_origin_kind, raw,
                                 primary=False)
            path_obj = dst
            created = True
        # Link / replacement semantics -------------------------------------
        if role is None:
            if replace:
                existing_primary = c.execute(
                    "SELECT pa.link_id FROM paper_assets pa JOIN assets a "
                    "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind=? "
                    "AND pa.role='primary' AND pa.status<>'superseded'",
                    (paper_id, kind)).fetchall()
                role = "primary"
            else:
                has_primary = c.execute(
                    "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                    "WHERE pa.paper_id=? AND a.kind=? AND pa.role='primary' "
                    "AND pa.status<>'superseded' LIMIT 1",
                    (paper_id, kind)).fetchone()
                role = "primary" if not has_primary else "supplement"
        if role == "primary":
            self._demote_primary(c, paper_id, kind)
        if search_enabled is None:
            search_enabled = (kind == "md" and role == "primary")
        rel = filename
        if not rel:
            rel = f"{asset_id}{'.pdf' if kind == 'pdf' else '.md'}"
        try:
            rel = pathnorm.normalize_rel_path(rel, label="filename")
        except pathnorm.PathValidationError as e:
            raise AssetValidationError(str(e)) from e
        if "/" in rel:
            # uploaded/downloaded filenames are display names only; keep the
            # final component (never traverse directories with them)
            rel = rel.split("/")[-1]
        link_id = self._insert_link(
            c, paper_id=paper_id, asset_id=asset_id, role=role,
            search_enabled=bool(search_enabled), status="indexed", rel_path=rel)
        self._refresh_statuses(c, paper_id, (kind,))
        if kind == "md":
            self._reindex_body(c, paper_id)
        return {
            "asset_id": asset_id, "link_id": link_id, "paper_id": paper_id,
            "kind": kind, "sha256": sha256, "size": int(size),
            "storage_rel": storage_rel, "origin_path": origin_path,
            "path": str(path_obj), "role": role,
            "search_enabled": bool(search_enabled), "created": created,
            "reused": bool(reuse_asset_id), "status": "indexed",
        }

    def _load_content(self, *, data: bytes | None, source_path: Path | str | None,
                      kind: str) -> tuple[str, int]:
        if data is not None:
            if not isinstance(data, (bytes, bytearray)):
                raise AssetValidationError("data must be bytes")
            b = bytes(data)
            return _sha256_bytes(b), len(b)
        if source_path is not None:
            p = Path(str(source_path))
            try:
                return _file_meta(p)
            except OSError as e:
                raise AssetValidationError(f"source file unreadable: {e}") from e
        raise AssetValidationError(f"{kind} content (data or source_path) required")

    # ------------------------------------------------------------ 1) upload
    def upload(self, *, idempotency_key: str, filename: str | None = None,
               data: bytes | None = None, source_path: Path | str | None = None,
               paper_id: int | None = None, folder: str | None = None,
               import_root: str = "pdf-upload", kind: str = "pdf",
               replace: bool = True, role: str | None = None,
               search_enabled: bool | None = None,
               reuse_asset_id: str | None = None,
               source_ref: str = "",
               caller_id: str = "api") -> dict:
        self._require_v2()
        if kind not in ("pdf", "md"):
            raise AssetValidationError("upload kind must be pdf or md")
        filename_given = filename is not None
        if filename is None:
            filename = Path(str(source_path)).name if source_path else f"upload.{kind}"
        try:
            norm_name = pathnorm.normalize_rel_path(filename, label="filename")
        except pathnorm.PathValidationError as e:
            raise AssetValidationError(str(e)) from e
        if "/" in norm_name:
            raise AssetValidationError("filename must not contain path separators")
        if data is None and source_path is None and reuse_asset_id:
            # Explicit link-only reuse: no new content needs to be supplied.
            row = self.db._conn.execute(
                "SELECT sha256, size, kind FROM assets WHERE asset_id=?",
                (reuse_asset_id,)).fetchone()
            if not row:
                raise AssetStoreNotFound(f"asset {reuse_asset_id} not found")
            if row["kind"] != kind:
                raise AssetConflict(
                    f"cannot reuse asset {reuse_asset_id}: kind {row['kind']} != {kind}")
            sha, size = str(row["sha256"]), int(row["size"])
        else:
            sha, size = self._load_content(data=data, source_path=source_path,
                                           kind=kind)
        payload = {
            "op": "upload", "paper_id": paper_id, "folder": folder,
            "import_root": import_root, "kind": kind,
            # a temp source path's basename is not a stable logical identity
            "filename": norm_name if filename_given else None,
            "sha256": sha, "size": size, "replace": bool(replace),
            "role": role, "search_enabled": search_enabled,
            "reuse_asset_id": reuse_asset_id, "source_ref": source_ref,
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id, folder=folder,
                                     import_root=import_root)
            res = self._ingest_new_content(
                c, ctx, paper_id=pid, kind=kind, sha256=sha, size=size,
                source="upload", data=data, source_path=source_path,
                filename=norm_name, reuse_asset_id=reuse_asset_id,
                replace=replace, role=role, search_enabled=search_enabled,
                source_ref=source_ref, source_origin_kind="upload")
            res["paper_folder_created"] = bool(paper_id is None)
            return res
        return self._op(caller_id, "upload", idempotency_key, payload, fn)

    def upload_pdf(self, **kwargs) -> dict:
        kwargs.setdefault("kind", "pdf")
        return self.upload(**kwargs)

    # --------------------------------------------------------- 2) redownload
    def redownload(self, *, paper_id: int, idempotency_key: str,
                   source_path: Path | str | None = None,
                   data: bytes | None = None, source_ref: str = "",
                   filename: str | None = None, kind: str = "pdf",
                   replace: bool = True, role: str | None = None,
                   reuse_asset_id: str | None = None,
                   caller_id: str = "api") -> dict:
        self._require_v2()
        if kind not in ("pdf", "md"):
            raise AssetValidationError("redownload kind must be pdf or md")
        filename_given = filename is not None
        if filename is None:
            filename = Path(str(source_path)).name if source_path else None
        norm_name = None
        if filename:
            try:
                norm_name = pathnorm.normalize_rel_path(
                    filename, label="filename").split("/")[-1]
            except pathnorm.PathValidationError as e:
                raise AssetValidationError(str(e)) from e
        sha, size = self._load_content(data=data, source_path=source_path,
                                       kind=kind)
        # Temp staging paths never enter the fingerprint; logical source_ref
        # (URL / chain / task identity) does.
        payload = {
            "op": "redownload", "paper_id": int(paper_id), "kind": kind,
            "filename": norm_name if filename_given else None,
            "sha256": sha, "size": size,
            "source_ref": str(source_ref or ""), "replace": bool(replace),
            "role": role, "reuse_asset_id": reuse_asset_id,
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            res = self._ingest_new_content(
                c, ctx, paper_id=pid, kind=kind, sha256=sha, size=size,
                source="download", data=data, source_path=source_path,
                filename=norm_name, reuse_asset_id=reuse_asset_id,
                replace=replace, role=role, search_enabled=None,
                source_ref=source_ref, source_origin_kind="download")
            return res
        return self._op(caller_id, "redownload", idempotency_key, payload, fn)

    download_pdf = redownload

    # ------------------------------------------- 3/5) markdown write engine
    @staticmethod
    def _normalise_images(images) -> list[tuple[str, bytes | Path]]:
        """Normalise caller image inputs -> [(normalized relative path, content)].

        Colliding casefold/NFC paths are rejected instead of silently renaming.
        """
        items: list[tuple[str, bytes | Path]] = []
        if not images:
            return items
        if isinstance(images, dict):
            raw_items = list(images.items())
        else:
            raw_items = []
            for item in images:
                if isinstance(item, (tuple, list)) and len(item) == 2:
                    raw_items.append((item[0], item[1]))
                else:
                    p = Path(str(item))
                    raw_items.append((f"images/{p.name}", item))
        seen: dict[str, str] = {}
        for raw_rel, content in raw_items:
            rel0 = str(raw_rel).replace("\\", "/")
            if "/" not in rel0:
                rel0 = f"images/{rel0}"
            try:
                rel = pathnorm.normalize_rel_path(rel0, label="image path")
            except pathnorm.PathValidationError as e:
                raise AssetValidationError(str(e)) from e
            # Existing image contract is exactly images/{name} (one folder).
            if not rel.startswith("images/") or rel.count("/") != 1:
                raise AssetValidationError(
                    f"image path must be images/<name>: {rel!r}")
            k = pathnorm.path_key(rel)
            if k in seen:
                raise AssetConflict(
                    f"image paths collide on Windows: {seen[k]!r} vs {rel!r} "
                    f"(path_key={k!r})")
            seen[k] = rel
            if isinstance(content, (bytes, bytearray)):
                items.append((rel, bytes(content)))
            else:
                p = Path(str(content))
                if not _io_path(p).is_file():
                    raise AssetValidationError(f"image source missing: {content}")
                items.append((rel, p))
        return items

    @staticmethod
    def _content_meta(content: bytes | Path) -> tuple[str, int]:
        if isinstance(content, bytes):
            return _sha256_bytes(content), len(content)
        return _file_meta(content)

    def _rewrite_md_images(self, md_text: str, available: set[str],
                           *, label: str = "markdown") -> tuple[str, list[str]]:
        used: list[str] = []

        def repl(m: re.Match) -> str:
            alt, raw_src = m.group(1), m.group(2).strip()
            if raw_src.startswith("<") and raw_src.endswith(">"):
                raw_src = raw_src[1:-1].strip()
            low = raw_src.lower()
            if low.startswith(("http://", "https://", "data:")) or raw_src.startswith("#"):
                return m.group(0)
            if "\\" in raw_src:
                raise AssetValidationError(
                    f"unsafe backslash in {label} image reference: {raw_src!r}")
            if "?" in raw_src or "#" in raw_src:
                raise AssetValidationError(
                    f"unsafe query/fragment in {label} image reference: {raw_src!r}")
            src = unquote(raw_src)
            # URL-decoded path must still be a safe Windows relative path.
            try:
                rel = pathnorm.normalize_rel_path(src, label="image reference")
            except pathnorm.PathValidationError as e:
                raise AssetValidationError(str(e)) from e
            target = None
            if rel in available:
                target = rel
            elif "/" not in rel and f"images/{rel}" in available:
                target = f"images/{rel}"
            if target is None:
                raise AssetValidationError(
                    f"unresolved {label} image reference: {raw_src!r}")
            if target not in used:
                used.append(target)
            return f"![{alt}]({target})"
        return _IMAGE_MD_RE.sub(repl, md_text or ""), used

    def _base_md_components(self, c: sqlite3.Connection, parent_asset_id: str | None
                            ) -> dict[str, dict]:
        if not parent_asset_id:
            return {}
        rows = c.execute(
            "SELECT ac.*, a.sha256, a.size, a.storage_rel, a.origin_path, "
            "a.kind, a.status AS asset_status FROM asset_components ac "
            "JOIN assets a ON a.asset_id=ac.child_asset_id "
            "WHERE ac.parent_asset_id=? AND ac.relation='image' "
            "ORDER BY ac.ordinal, ac.relative_path", (parent_asset_id,)).fetchall()
        out = {}
        for r in rows:
            out[r["relative_path"]] = dict(r)
        return out

    def _write_markdown_operation(self, c: sqlite3.Connection, ctx: _OpContext, *,
                                  paper_id: int, md_text: str,
                                  images: list[tuple[str, bytes | Path]],
                                  source: str, operation: str,
                                  base_asset_id: str | None,
                                  reuse_asset_id: str | None,
                                  reuse_components,
                                  search_enabled: bool,
                                  replace: bool = True) -> dict:
        root = self._require_root()
        # Existing base components (manual edit can explicitly reuse or copy).
        base_comp = self._base_md_components(c, base_asset_id)
        reuse_list = []
        if reuse_components:
            if isinstance(reuse_components, dict):
                reuse_list = list(reuse_components.values())
            elif isinstance(reuse_components, (str, bytes)):
                reuse_list = [reuse_components]
            else:
                reuse_list = list(reuse_components)
        reuse_paths: set[str] = set()
        reuse_ids: set[str] = set()
        for item in reuse_list:
            if isinstance(item, dict):
                if item.get("relative_path"):
                    try:
                        reuse_paths.add(pathnorm.normalize_rel_path(
                            item["relative_path"]))
                    except pathnorm.PathValidationError as e:
                        raise AssetValidationError(str(e)) from e
                if item.get("asset_id"):
                    reuse_ids.add(str(item["asset_id"]))
            else:
                s = str(item).replace("\\", "/")
                if s in base_comp:
                    reuse_paths.add(s)
                else:
                    reuse_ids.add(s)
        for relp, comp in base_comp.items():
            if comp["child_asset_id"] in reuse_ids:
                reuse_paths.add(relp)
        # Validate explicit reuse references are actually on the base asset.
        for relp in reuse_paths:
            if relp not in base_comp:
                raise AssetValidationError(
                    f"reuse component {relp!r} is not a component of base asset")
        for cid in reuse_ids:
            if cid not in {v["child_asset_id"] for v in base_comp.values()}:
                raise AssetValidationError(
                    f"reuse component asset {cid!r} is not a component of base asset")

        new_by_rel = {rel: content for rel, content in images}
        available = set(base_comp) | set(new_by_rel)
        rewritten, used = self._rewrite_md_images(
            md_text, available, label=f"{operation} markdown")
        md_bytes = rewritten.encode("utf-8")
        md_sha, md_size = _sha256_bytes(md_bytes), len(md_bytes)

        md_asset_id: str
        reused_md_row = None
        if reuse_asset_id:
            reused_md_row = self._reusable_asset(
                c, reuse_asset_id, kind="md", sha256=md_sha, size=md_size)
            md_asset_id = str(reused_md_row["asset_id"])
            md_path_obj = self.resolve_asset_path(dict(reused_md_row)) or Path(
                str(reused_md_row["storage_rel"]))
            md_storage = str(reused_md_row["storage_rel"] or "")
            md_origin = str(reused_md_row["origin_path"])
            md_created = False
        else:
            md_asset_id = self._new_asset_id()
            md_dst = root / "data" / "mineru" / f"{md_asset_id}.md"
            sha, size = self._write_exclusive(
                md_dst, data=md_bytes, expected_sha=md_sha,
                expected_size=md_size, ctx=ctx)
            md_storage = self._storage_rel(md_dst)
            md_origin = self._abs_record(md_dst)
            self._insert_asset(
                c, asset_id=md_asset_id, sha256=sha, kind="md", size=size,
                storage_rel=md_storage, origin_path=md_origin, source=source,
                status="available", origin_kind="managed",
                origin_raw=md_origin)
            md_path_obj = md_dst
            md_created = True

        # ---- child images (new assets or explicit reuse) --------------------
        img_dir = root / "data" / "mineru" / f"{md_asset_id}_images"
        components_out: list[dict] = []
        image_assets_out: list[dict] = []
        child_for_rel: dict[str, str] = {}
        # Explicitly reused base components keep their existing asset/file.
        for relp in sorted(reuse_paths):
            comp = base_comp[relp]
            child_for_rel[relp] = comp["child_asset_id"]
            image_assets_out.append({
                "relative_path": relp, "asset_id": comp["child_asset_id"],
                "reused": True, "created": False,
                "path": str(self.resolve_asset_path(dict(comp)) or ""),
            })
        # New images, plus unchanged base images copied to new child assets
        # (never implicitly reused - reuse must be explicit).
        all_rels = list(used)
        for relp in sorted(new_by_rel):
            if relp not in all_rels:
                all_rels.append(relp)
        # Unchanged base images that the edited markdown still references are
        # copied into NEW child assets (never implicitly reused); unreferenced
        # images are simply left with the old MD asset.
        for relp in sorted(base_comp):
            if relp in new_by_rel or relp in reuse_paths:
                continue
            if relp in used:
                all_rels.append(relp)
        seen_new: dict[str, str] = {}
        for idx, relp in enumerate(dict.fromkeys(all_rels)):
            if relp in child_for_rel:
                continue
            k = pathnorm.path_key(relp)
            if k in seen_new and seen_new[k] != relp:
                raise AssetConflict(
                    f"image paths collide: {seen_new[k]!r} vs {relp!r}")
            seen_new[k] = relp
            if relp in new_by_rel:
                content = new_by_rel[relp]
            elif relp in base_comp:
                comp = base_comp[relp]
                content_path = self.resolve_asset_path(dict(comp))
                if not content_path:
                    raise AssetValidationError(
                        f"base image file missing for {relp!r}")
                content = content_path
            else:
                raise AssetValidationError(
                    f"image {relp!r} is referenced but was not supplied")
            sha, size = self._content_meta(content)
            child_id = self._new_asset_id()
            sub = relp[7:] if relp.startswith("images/") else relp
            dst = img_dir.joinpath(*sub.split("/"))
            pathnorm.ensure_within(root / "data" / "mineru", dst)
            if isinstance(content, bytes):
                self._write_exclusive(dst, data=content, expected_sha=sha,
                                      expected_size=size, ctx=ctx)
            else:
                self._write_exclusive(dst, source_path=content,
                                      expected_sha=sha, expected_size=size,
                                      ctx=ctx)
            child_storage = self._storage_rel(dst)
            child_origin = self._abs_record(dst)
            self._insert_asset(
                c, asset_id=child_id, sha256=sha, kind="image", size=size,
                storage_rel=child_storage, origin_path=child_origin,
                source=source, status="available", origin_kind="managed",
                origin_raw=child_origin)
            child_for_rel[relp] = child_id
            image_assets_out.append({
                "relative_path": relp, "asset_id": child_id,
                "reused": False, "created": True,
                "path": child_origin,
            })
            # compatibility supplement link for the paper; images did not have
            # a primary role in the old model.
            self._insert_link(
                c, paper_id=paper_id, asset_id=child_id, role="supplement",
                search_enabled=False, status="indexed", rel_path=relp)
        # Components (ordered by markdown appearance then remaining paths).
        ordered_rels = []
        for relp in used + sorted(child_for_rel):
            if relp in child_for_rel and relp not in ordered_rels:
                ordered_rels.append(relp)
        for relp in sorted(child_for_rel):
            if relp not in ordered_rels:
                ordered_rels.append(relp)
        # collision check for components (unique parent, relation, path_key)
        keys: dict[str, str] = {}
        for ordinal, relp in enumerate(ordered_rels):
            k = pathnorm.path_key(relp)
            if k in keys and keys[k] != relp:
                raise AssetConflict(
                    f"component path collision: {keys[k]!r} vs {relp!r}")
            keys[k] = relp
            child_id = child_for_rel[relp]
            try:
                c.execute(
                    "INSERT INTO asset_components(parent_asset_id, child_asset_id, "
                    "relation, ordinal, relative_path, path_key, created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (md_asset_id, child_id, "image", ordinal, relp, k, _now()))
            except sqlite3.IntegrityError as e:
                raise AssetConflict(f"component collision for {relp!r}: {e}") from e
            components_out.append({
                "parent_asset_id": md_asset_id, "child_asset_id": child_id,
                "relation": "image", "ordinal": ordinal,
                "relative_path": relp, "path_key": k,
            })

        # ---- old links + new MD primary link ------------------------------
        old_md_links = []
        for row in self._active_links(c, paper_id, kind="md"):
            old_md_links.append(dict(row))
        if replace:
            self._demote_primary(c, paper_id, "md")
        # Demote old child image links of replaced MDs unless reused/current;
        # their asset rows/components stay untouched.
        current_children = {v["asset_id"] for v in image_assets_out}
        for old in old_md_links:
            comps = c.execute(
                "SELECT child_asset_id FROM asset_components WHERE parent_asset_id=?",
                (old["asset_id"],)).fetchall()
            for comp in comps:
                cid = comp["child_asset_id"]
                if cid in current_children:
                    continue
                for lr in c.execute(
                        "SELECT link_id FROM paper_assets WHERE paper_id=? "
                        "AND asset_id=? AND status<>'superseded'",
                        (paper_id, cid)).fetchall():
                    self._demote_link(c, lr["link_id"])
        # Ensure reused child assets have an active link on this paper.
        for relp in sorted(reuse_paths):
            cid = base_comp[relp]["child_asset_id"]
            has = c.execute(
                "SELECT 1 FROM paper_assets WHERE paper_id=? AND asset_id=? "
                "AND status<>'superseded' LIMIT 1", (paper_id, cid)).fetchone()
            if not has:
                self._insert_link(
                    c, paper_id=paper_id, asset_id=cid, role="supplement",
                    search_enabled=False, status="indexed", rel_path=relp)
        md_role = "primary" if replace else "supplement"
        link_id = self._insert_link(
            c, paper_id=paper_id, asset_id=md_asset_id, role=md_role,
            search_enabled=bool(search_enabled), status="indexed",
            rel_path=f"{md_asset_id}.md")
        self._refresh_statuses(c, paper_id, ("md",))
        body = self._reindex_body(c, paper_id)
        return {
            "asset_id": md_asset_id, "link_id": link_id,
            "md_asset_id": md_asset_id, "md_link_id": link_id,
            "paper_id": paper_id, "kind": "md", "sha256": md_sha,
            "size": md_size, "storage_rel": md_storage,
            "origin_path": md_origin, "path": str(md_path_obj),
            "md_path": str(md_path_obj), "role": md_role,
            "search_enabled": bool(search_enabled), "created": md_created,
            "reused": bool(reuse_asset_id), "status": "indexed",
            "images": len(image_assets_out),
            "image_assets": image_assets_out,
            "components": components_out,
            "rewritten_markdown": rewritten,
            "body_chars": len(body),
            "demoted_links": [o["link_id"] for o in old_md_links],
        }

    # --------------------------------------------------- 3) markdown convert
    def md_reconvert(self, *, paper_id: int, idempotency_key: str,
                     md_text: str | None = None,
                     md_path: Path | str | None = None,
                     images=None, source: str = "convert",
                     search_enabled: bool = True,
                     reuse_asset_id: str | None = None,
                     caller_id: str = "api") -> dict:
        self._require_v2()
        if md_text is None:
            if md_path is None:
                raise AssetValidationError("md_text or md_path is required")
            try:
                md_text = _io_path(md_path).read_text(encoding="utf-8",
                                                      errors="replace")
            except OSError as e:
                raise AssetValidationError(f"markdown source unreadable: {e}") from e
        normalized_imgs = self._normalise_images(images)
        img_meta = []
        for rel, content in normalized_imgs:
            sha, size = self._content_meta(content)
            img_meta.append((rel, content, sha, size))
        # Rewrite references against the supplied images before fingerprinting
        # so retries with equivalent path spellings share a fingerprint.
        avail = {rel for rel, _, _, _ in img_meta}
        rewritten, used = self._rewrite_md_images(md_text, avail,
                                                  label="reconvert markdown")
        md_sha = _sha256_bytes(rewritten.encode("utf-8"))
        payload = {
            "op": "md_reconvert", "paper_id": int(paper_id),
            "md_sha256": md_sha, "md_chars": len(rewritten),
            "images": [[rel, sha, size] for rel, _, sha, size in img_meta],
            "source": source, "search_enabled": bool(search_enabled),
            "reuse_asset_id": reuse_asset_id,
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            return self._write_markdown_operation(
                c, ctx, paper_id=pid, md_text=rewritten, images=normalized_imgs,
                source=source, operation="md_reconvert",
                base_asset_id=None, reuse_asset_id=reuse_asset_id,
                reuse_components=None, search_enabled=search_enabled)
        return self._op(caller_id, "md_reconvert", idempotency_key, payload, fn)

    reconvert_markdown = md_reconvert

    # ------------------------------------------------------- 5) markdown edit
    def md_edit(self, *, paper_id: int, idempotency_key: str, md_text: str,
                base_asset_id: str | None = None, images=None,
                reuse_components=None,
                reuse_asset_id: str | None = None,
                search_enabled: bool = True, source: str = "md_edit",
                caller_id: str = "local") -> dict:
        self._require_v2()
        if not isinstance(md_text, str):
            raise AssetValidationError("md_text must be a string")
        normalized_imgs = self._normalise_images(images)
        img_meta = []
        payload_imgs = []
        for rel, content in normalized_imgs:
            sha, size = self._content_meta(content)
            img_meta.append((rel, content, sha, size))
            payload_imgs.append([rel, sha, size])
        # Fingerprint only immutable request inputs. Omitted base_asset_id is
        # resolved inside the transaction on first execution; a retry with the
        # same key must replay rather than re-resolve a newly created primary.
        reuse_sig = None
        if reuse_components:
            if isinstance(reuse_components, dict):
                reuse_sig = sorted(str(v) for v in reuse_components.values())
            elif isinstance(reuse_components, (str, bytes)):
                reuse_sig = [str(reuse_components)]
            else:
                reuse_sig = sorted(
                    (item.get("relative_path") or item.get("asset_id")
                     if isinstance(item, dict) else str(item))
                    for item in reuse_components)
        payload = {
            "op": "md_edit", "paper_id": int(paper_id),
            "base_asset_id": base_asset_id,
            "md_sha256": _sha256_bytes(md_text.encode("utf-8")),
            "md_chars": len(md_text), "images": payload_imgs,
            "reuse_components": reuse_sig,
            "reuse_asset_id": reuse_asset_id,
            "search_enabled": bool(search_enabled),
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            b = base_asset_id
            if b is None:
                row = c.execute(
                    "SELECT pa.asset_id FROM paper_assets pa JOIN assets a "
                    "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind='md' "
                    "AND pa.role='primary' AND pa.status<>'superseded' "
                    "ORDER BY pa.link_id LIMIT 1", (pid,)).fetchone()
                if row:
                    b = str(row["asset_id"])
            if b:
                b_asset = self._get_asset(c, b)
                if b_asset["kind"] != "md":
                    raise AssetValidationError(
                        f"base asset {b} is not Markdown")
                linked = c.execute(
                    "SELECT 1 FROM paper_assets WHERE paper_id=? AND asset_id=? "
                    "LIMIT 1", (pid, b)).fetchone()
                if not linked:
                    raise AssetValidationError(
                        f"base asset {b} is not linked to paper {pid}")
            return self._write_markdown_operation(
                c, ctx, paper_id=pid, md_text=md_text, images=normalized_imgs,
                source=source, operation="md_edit", base_asset_id=b,
                reuse_asset_id=reuse_asset_id,
                reuse_components=reuse_components,
                search_enabled=search_enabled)
        return self._op(caller_id, "md_edit", idempotency_key, payload, fn)

    edit_markdown = md_edit

    def set_search_enabled(self, *, paper_id: int, enabled: bool,
                           link_id: int | None = None,
                           asset_id: str | None = None,
                           idempotency_key: str | None = None,
                           caller_id: str = "api") -> dict:
        """Toggle ``paper_assets.search_enabled`` and rebuild the FTS body.

        Turning search off truly removes the old body (the rebuild reads only
        active ``search_enabled=1`` Markdown links, not a cached old body).
        """
        self._require_v2()
        payload = {"op": "set_search_enabled", "paper_id": int(paper_id),
                   "enabled": bool(enabled), "link_id": link_id,
                   "asset_id": asset_id}

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            if link_id is not None:
                cur = c.execute(
                    "UPDATE paper_assets SET search_enabled=? WHERE link_id=? "
                    "AND paper_id=?", (1 if enabled else 0, int(link_id), pid))
            elif asset_id:
                cur = c.execute(
                    "UPDATE paper_assets SET search_enabled=? WHERE asset_id=? "
                    "AND paper_id=?", (1 if enabled else 0, str(asset_id), pid))
            else:
                cur = c.execute(
                    "UPDATE paper_assets SET search_enabled=? WHERE paper_id=? "
                    "AND asset_id IN (SELECT asset_id FROM assets WHERE kind='md')",
                    (1 if enabled else 0, pid))
            if cur.rowcount:
                indexing.mark_body_stale_in_tx(c, pid)
            body = self._reindex_body(c, pid)
            return {"paper_id": pid, "search_enabled": bool(enabled),
                    "affected": cur.rowcount, "body_chars": len(body)}
        if idempotency_key:
            return self._op(caller_id, "set_search_enabled", idempotency_key,
                            payload, fn)
        self._deferred_triggers = []
        try:
            with self.db.tx() as c:
                result = fn(c, _OpContext())
        except BaseException:
            self._deferred_triggers = []
            raise
        self._run_deferred_triggers()
        return result

    # -------------------------------------------- 4) external scan changes
    def observe_file(self, *, paper_id: int, idempotency_key: str,
                     path: Path | str, kind: str, rel_path: str,
                     sha256: str | None = None, size: int | None = None,
                     mtime: str = "", source: str = "scan",
                     refresh_status: bool = True,
                     caller_id: str = "importer") -> dict:
        self._require_v2()
        if kind not in _KINDS:
            raise AssetValidationError(f"invalid kind {kind!r}")
        try:
            rel = pathnorm.normalize_rel_path(rel_path, label="rel_path")
        except pathnorm.PathValidationError as e:
            raise AssetValidationError(str(e)) from e
        raw = str(path)
        exists = _io_path(raw).is_file() if raw else False
        if exists:
            if sha256 is None or size is None:
                h_sha, h_size = _file_meta(raw)
                sha256 = sha256 or h_sha
                size = int(size if size is not None else h_size)
            else:
                sha256 = str(sha256)
                size = int(size)
        else:
            sha256 = str(sha256) if sha256 is not None else ""
            size = int(size or 0)
        norm_abs = pathnorm.normalize_abs_path(raw) if raw else ""
        payload = {
            "op": "observe_file", "paper_id": int(paper_id), "kind": kind,
            "rel_path": rel, "path_norm": norm_abs, "exists": bool(exists),
            "sha256": sha256, "size": int(size), "source": source,
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            active = c.execute(
                "SELECT pa.*, a.sha256 AS asset_sha, a.size AS asset_size, "
                "a.status AS asset_status, a.storage_rel, a.origin_path "
                "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                "WHERE pa.paper_id=? AND pa.status<>'superseded' "
                "ORDER BY pa.link_id", (pid,)).fetchall()
            current = None
            for r in active:
                if r["rel_path"] == rel:
                    # kind check
                    krow = c.execute("SELECT kind FROM assets WHERE asset_id=?",
                                     (r["asset_id"],)).fetchone()
                    if krow and krow["kind"] == kind:
                        current = r
                        break
            if not exists:
                if current is not None:
                    changed_state = False
                    if current["asset_status"] != "missing":
                        c.execute("UPDATE assets SET status='missing', updated_at=? "
                                  "WHERE asset_id=?", (_now(), current["asset_id"]))
                        changed_state = True
                    idx_row = c.execute(
                        "SELECT state FROM asset_index_state WHERE asset_id=?",
                        (current["asset_id"],)).fetchone()
                    if idx_row and idx_row["state"] != "missing":
                        indexing.set_asset_index_state_in_tx(
                            c, current["asset_id"], state="missing",
                            indexed_sha256=None, error="asset file not found")
                        changed_state = True
                    if changed_state and kind == "md":
                        indexing.mark_body_stale_in_tx(c, pid)
                    return {
                        "asset_id": current["asset_id"],
                        "link_id": int(current["link_id"]), "paper_id": pid,
                        "kind": kind, "rel_path": rel, "sha256": sha256,
                        "size": int(size), "created": False, "changed": True,
                        "unchanged": False, "missing": True,
                        "index_state_changed": bool(changed_state and kind == "md"),
                        "index_asset_id": current["asset_id"] if changed_state else None,
                        "path": str(current["origin_path"] or ""),
                    }
                return {
                    "asset_id": None, "link_id": None, "paper_id": pid,
                    "kind": kind, "rel_path": rel, "sha256": sha256,
                    "size": int(size), "created": False, "changed": False,
                    "unchanged": True, "missing": True, "path": raw,
                }
            if current is not None and current["asset_sha"] == sha256 and \
                    int(current["asset_size"]) == int(size):
                # Same content on same relative path: NO new asset/file.
                state_changed = False
                if current["asset_status"] != "available":
                    c.execute("UPDATE assets SET status='available', updated_at=? "
                              "WHERE asset_id=?", (_now(), current["asset_id"]))
                    state_changed = True
                idx_row = c.execute(
                    "SELECT state, indexed_sha256 FROM asset_index_state "
                    "WHERE asset_id=?", (current["asset_id"],)).fetchone()
                if idx_row is None or idx_row["state"] != "indexed" or \
                        (idx_row["indexed_sha256"] or "") != current["asset_sha"]:
                    indexing.set_asset_index_state_in_tx(
                        c, current["asset_id"], state="indexed",
                        indexed_sha256=current["asset_sha"], error="")
                    state_changed = True
                # A new location for the same content is recorded as another
                # origin on the existing asset (path_raw/path_norm preserved).
                if raw:
                    self._add_origin(c, current["asset_id"], "original", raw,
                                     primary=False)
                self._attach_components(c, pid)
                if state_changed and kind == "md":
                    indexing.mark_body_stale_in_tx(c, pid)
                    self._reindex_body(c, pid)
                return {
                    "asset_id": current["asset_id"],
                    "link_id": int(current["link_id"]), "paper_id": pid,
                    "kind": kind, "rel_path": rel, "sha256": sha256,
                    "size": int(size), "created": False, "changed": False,
                    "unchanged": True, "missing": False,
                    "index_state_changed": bool(state_changed and kind == "md"),
                    "index_asset_id": current["asset_id"] if state_changed else None,
                    "path": raw,
                }
            # New content (or new file): new asset object, referenced in place.
            asset_id = self._new_asset_id()
            storage_rel = raw
            if self.root is not None:
                # If the external file happens to live under the data root keep
                # a portable relative storage key; otherwise raw path is kept.
                try:
                    if pathnorm.normalize_abs_path(raw).startswith(
                            pathnorm.normalize_abs_path(self.root) + "/"):
                        storage_rel = self._storage_rel(Path(raw))
                except Exception:
                    pass
            self._insert_asset(
                c, asset_id=asset_id, sha256=sha256, kind=kind, size=int(size),
                storage_rel=storage_rel, origin_path=raw, source=source,
                status="available", mtime=mtime, origin_kind="original",
                origin_raw=raw)
            self._demote_same_path(c, pid, kind, rel)
            has_primary = c.execute(
                "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                "WHERE pa.paper_id=? AND a.kind=? AND pa.role='primary' "
                "AND pa.status<>'superseded' LIMIT 1", (pid, kind)).fetchone()
            role = "primary" if (kind in ("pdf", "md") and not has_primary) \
                else "supplement"
            link_id = self._insert_link(
                c, paper_id=pid, asset_id=asset_id, role=role,
                search_enabled=(kind == "md"), status="indexed",
                rel_path=rel)
            self._attach_components(c, pid)
            if refresh_status:
                self._refresh_statuses(c, pid, (kind,))
            if kind == "md":
                self._reindex_body(c, pid)
            return {
                "asset_id": asset_id, "link_id": link_id, "paper_id": pid,
                "kind": kind, "rel_path": rel, "sha256": sha256,
                "size": int(size), "storage_rel": storage_rel,
                "origin_path": raw, "path": raw, "created": True,
                "changed": True, "unchanged": False, "missing": False,
            }
        res = self._op(caller_id, "observe_file", idempotency_key, payload, fn)
        if res.get("index_state_changed") and res.get("index_asset_id"):
            self._fanout_asset_state(res["index_asset_id"])
        return res

    def _fanout_asset_state(self, asset_id: str) -> None:
        try:
            self.db.rebuild_papers_for_asset(
                asset_id, cfg=self.cfg, root=self.root)
        except Exception:
            # The asset state change itself is already committed; a fanout
            # failure is recorded per-paper by rebuild_papers_for_asset.
            pass

    scan_change = observe_file
    scan_observe = observe_file

    def compat_upsert_file(self, *, paper_id: int, kind: str, path: Path | str,
                           rel_path: str, sha256: str, size: int, mtime: str,
                           idempotency_key: str) -> dict:
        """Legacy ``Database.upsert_file`` shim (tests/old callers).

        Unlike external scan observation, the legacy call always indexes the
        given path even when the fake/fixture file is absent.  Content changes
        still create a new asset/link and keep the previous one.
        """
        self._require_v2()
        if kind not in _KINDS:
            raise AssetValidationError(f"invalid kind {kind!r}")
        try:
            rel = pathnorm.normalize_rel_path(rel_path, label="rel_path")
        except pathnorm.PathValidationError as e:
            raise AssetValidationError(str(e)) from e
        raw = str(path)
        exists = False
        actual_ok = False
        try:
            exists = _io_path(raw).is_file()
            if exists:
                h_actual, s_actual = _file_meta(raw)
                actual_ok = (h_actual == str(sha256) and s_actual == int(size))
        except OSError:
            exists = False
            actual_ok = False
        payload = {
            "op": "compat_upsert_file", "paper_id": int(paper_id),
            "kind": kind, "path": raw, "rel_path": rel,
            "sha256": str(sha256), "size": int(size), "mtime": str(mtime),
        }

        def fn(c: sqlite3.Connection, ctx: _OpContext) -> dict:
            pid = self._ensure_paper(c, paper_id)
            active = c.execute(
                "SELECT pa.*, a.sha256 AS asset_sha, a.size AS asset_size, "
                "a.kind AS asset_kind FROM paper_assets pa JOIN assets a "
                "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND "
                "pa.status<>'superseded' ORDER BY pa.link_id", (pid,)).fetchall()
            current = None
            for r in active:
                if r["rel_path"] == rel and r["asset_kind"] == kind:
                    current = r
            if current is not None and current["asset_sha"] == str(sha256) \
                    and int(current["asset_size"]) == int(size):
                return {
                    "asset_id": current["asset_id"],
                    "link_id": int(current["link_id"]), "paper_id": pid,
                    "kind": kind, "rel_path": rel, "sha256": str(sha256),
                    "size": int(size), "path": raw, "created": False,
                    "reused": True,
                }
            asset_id = self._new_asset_id()
            status = "available" if (exists and actual_ok) else (
                "error" if exists else "missing")
            self._insert_asset(
                c, asset_id=asset_id, sha256=str(sha256), kind=kind,
                size=int(size), storage_rel=raw, origin_path=raw,
                source="upsert_file", status=status, mtime=str(mtime),
                origin_kind="original", origin_raw=raw)
            if current is not None:
                self._demote_link(c, int(current["link_id"]))
            has_primary = c.execute(
                "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                "WHERE pa.paper_id=? AND a.kind=? AND pa.role='primary' "
                "AND pa.status<>'superseded' LIMIT 1", (pid, kind)).fetchone()
            role = "primary" if (kind in ("pdf", "md") and not has_primary) \
                else "supplement"
            link_id = self._insert_link(
                c, paper_id=pid, asset_id=asset_id, role=role,
                search_enabled=(kind == "md"), status="indexed", rel_path=rel)
            self._attach_components(c, pid)
            if kind == "md":
                self._reindex_body(c, pid)
            return {
                "asset_id": asset_id, "link_id": link_id, "paper_id": pid,
                "kind": kind, "rel_path": rel, "sha256": str(sha256),
                "size": int(size), "storage_rel": raw, "origin_path": raw,
                "path": raw, "role": role,
                "search_enabled": (kind == "md"), "created": True,
                "reused": False,
            }
        return self._op("db-compat", "compat_upsert_file", idempotency_key,
                        payload, fn)

    # ------------------------------------------------------------- read view
    def paper_files(self, paper_id: int) -> list[dict]:
        """Current files of a paper in the legacy API shape + asset fields."""
        self._require_v2()
        with self.db._lock:
            rows = self.db._conn.execute(
                "SELECT f.id, f.paper_id, f.kind, f.rel_path, f.path, f.size, "
                "f.sha256, f.status, f.managed, f.created_at, f.managed_name, "
                "pa.link_id, pa.legacy_file_id, pa.asset_id, pa.role, "
                "pa.search_enabled FROM files f LEFT JOIN paper_assets pa "
                "ON (pa.legacy_file_id=f.id OR (pa.legacy_file_id IS NULL "
                "AND pa.link_id=f.id)) "
                "WHERE f.paper_id=? ORDER BY f.kind, f.rel_path, f.id",
                (paper_id,)).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["asset_id"] = d.get("asset_id")
                out.append(d)
            return out

    def summary(self) -> dict:
        self._require_v2()
        with self.db._lock:
            c = self.db._conn
            return {
                "assets": int(c.execute("SELECT COUNT(*) FROM assets").fetchone()[0]),
                "paper_assets": int(c.execute(
                    "SELECT COUNT(*) FROM paper_assets").fetchone()[0]),
                "asset_origins": int(c.execute(
                    "SELECT COUNT(*) FROM asset_origins").fetchone()[0]),
                "asset_components": int(c.execute(
                    "SELECT COUNT(*) FROM asset_components").fetchone()[0]),
                "asset_operations": int(c.execute(
                    "SELECT COUNT(*) FROM asset_operations").fetchone()[0]),
            }
