"""Explicit v1 -> v2 asset migration.

Nothing here runs on ``import lithub.main`` or on ``Database._open``: the
caller must explicitly invoke :func:`migrate_database` against a temporary
copy or after a manual backup decision.  The real library database is never
opened by this module unless the caller passes its path *and* opts in with
``allow_real_data=True``.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import pathnorm
from . import schema as v2schema

REQUIRED_LEGACY_COLUMNS = tuple(v2schema.LEGACY_FILE_COLUMNS)


class MigrationError(RuntimeError):
    """Raised internally when a migration invariant fails."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: Path | str) -> str:
    p = Path(str(path))
    if len(str(p)) > pathnorm.LONG_THRESHOLD:
        p = Path(pathnorm.add_long_prefix(str(p)))
    h = hashlib.sha256()
    with p.open("rb") as f:
        while True:
            b = f.read(1 << 20)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def _io_path(path: Path | str) -> Path:
    p = Path(str(path))
    s = str(p)
    if s.startswith("\\\\?\\"):
        return p
    if len(s) > pathnorm.LONG_THRESHOLD:
        return Path(pathnorm.add_long_prefix(s))
    return p


def _file_exists(path: Path | str) -> bool:
    try:
        return _io_path(path).is_file()
    except OSError:
        return False


def _file_stat(path: Path | str) -> os.stat_result | None:
    try:
        return _io_path(path).stat()
    except OSError:
        return None


def _json_compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), default=str)


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def _rows_digest(conn: sqlite3.Connection, table: str,
                 columns: tuple[str, ...], *, order_by: str = "id") -> str:
    h = hashlib.sha256()
    cols = ", ".join(columns)
    try:
        rows = conn.execute(f"SELECT {cols} FROM {table} ORDER BY {order_by}")
    except sqlite3.OperationalError:
        return ""
    for row in rows:
        item = {c: row[i] for i, c in enumerate(columns)}
        h.update(_json_compact(item).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    out: dict[str, int] = {}
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    for name in names:
        try:
            out[name] = int(conn.execute(
                f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
        except sqlite3.OperationalError:
            out[name] = -1
    return out


def _papers_digest(conn: sqlite3.Connection) -> str:
    cols = ("id", "import_root", "folder", "title", "year", "journal",
            "volume", "issue", "pages", "doi", "doi_normalized", "abstract",
            "keywords", "notes", "pdf_status", "md_status", "kind",
            "created_at", "updated_at")
    try:
        return _rows_digest(conn, "papers", cols)
    except sqlite3.OperationalError:
        return ""


def _legacy_files_digest(conn: sqlite3.Connection) -> str:
    """Canonical digest over the 12 legacy columns.

    Very old v1 databases may lack the phase-5 ``managed``/``managed_name``
    columns still; they are treated as their future migration defaults
    (0/NULL) so the backup digest, the pre-write digest and the post-switch
    digest stay identical without ALTERing before the backup.
    """
    cols = REQUIRED_LEGACY_COLUMNS
    try:
        existing = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        exprs = []
        for c in cols:
            if c in existing:
                exprs.append(f'"{c}"')
            elif c == "managed":
                exprs.append("0")
            elif c == "managed_name":
                exprs.append("NULL")
            else:
                exprs.append("NULL")
        h = hashlib.sha256()
        for row in conn.execute(
                f"SELECT {', '.join(exprs)} FROM files ORDER BY id"):
            item = {c: row[i] for i, c in enumerate(cols)}
            h.update(_json_compact(item).encode("utf-8"))
            h.update(b"\n")
        return h.hexdigest()
    except sqlite3.OperationalError:
        return ""


def _integrity_lines(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as e:
        return [f"integrity_check failed: {e}"]
    return [str(r[0]) for r in rows]


def _fk_errors(conn: sqlite3.Connection) -> list[str]:
    try:
        rows = conn.execute("PRAGMA foreign_key_check").fetchall()
    except sqlite3.DatabaseError as e:
        return [f"foreign_key_check failed: {e}"]
    return [_json_compact(tuple(r)) for r in rows]


def _split_integrity(lines: list[str]) -> tuple[list[str], list[str]]:
    """(fatal_errors, non_fatal_warnings) - Page never used is a warning."""
    import re
    fatal, warn = [], []
    for line in lines:
        if line.strip().lower() == "ok":
            continue
        if re.match(r"^Page \d+ is never used$", line.strip()):
            warn.append(line)
        else:
            fatal.append(line)
    return fatal, warn


def _infer_root(db_path: Path) -> Path:
    if db_path.parent.name.lower() == "data":
        return db_path.parent.parent
    return db_path.parent


def _protected_library_paths() -> list[Path]:
    """Candidate real library locations: the runtime data root (frozen exe
    directory or source project), the package root, and any database.path in
    their config.local.json. Config.load is deliberately not called here
    because it may create a local config file."""
    from .. import config as cfgmod
    roots: list[Path] = []
    try:
        roots.append(Path(cfgmod.default_root()))
    except Exception:
        pass
    try:
        roots.append(Path(cfgmod.PACKAGE_ROOT))
    except Exception:
        pass
    protected: list[Path] = []
    seen: set[str] = set()
    for root in roots:
        try:
            root = Path(root).resolve()
        except OSError:
            root = Path(root)
        candidates = [root / "data" / "library5r.db"]
        from ..core.libraries import profile
        if (root / "library.json").is_file():
            candidates.append(root / "data" / "library.db")
        local = profile(root) / "config" / "config.local.json"
        try:
            if local.is_file():
                raw = json.loads(local.read_text(encoding="utf-8"))
                db_cfg = (raw.get("database") or {}).get("path") \
                    if isinstance(raw, dict) and isinstance(raw.get("database"), dict) else None
                if db_cfg:
                    p = Path(str(db_cfg))
                    candidates.append(p if p.is_absolute() else root / p)
        except Exception:
            pass
        for p in candidates:
            key = _canonical_library_path(p)
            if key not in seen:
                seen.add(key)
                protected.append(Path(p))
    return protected


def _canonical_library_path(value: Path | str) -> str:
    """Canonical comparison key for the real-library guard.

    ``Path.resolve()`` on Windows keeps an existing ``\\\\?\\`` prefix, so a
    prefixed spelling of the real database must still match the plain
    protected path.  Strip the long-path prefix first and compare the same
    normalised absolute key on both sides.
    """
    s = pathnorm.strip_long_prefix(str(value))
    try:
        resolved = Path(s).resolve()
    except OSError:
        resolved = Path(s)
    return pathnorm.normalize_abs_path(str(resolved))


def _is_real_library(db_path: Path) -> bool:
    try:
        target = _canonical_library_path(db_path)
        for real in _protected_library_paths():
            if _canonical_library_path(real) == target:
                return True
        return False
    except Exception:
        return False


def _inside_existing_backup_dir(path: Path | str) -> bool:
    """True when path or any ancestor is an existing backup directory.

    Backup directories are read-only: a marker ``manifest.json`` (with a
    backup kind) or the ``database.db`` + manifest layout makes the directory
    and everything below it off-limits as a new backup target.
    """
    try:
        cur = Path(pathnorm.strip_long_prefix(str(path)))
        if cur.is_file():
            cur = cur.parent
        try:
            cur = cur.resolve()
        except OSError:
            cur = cur.absolute()
    except Exception:
        return False
    for _ in range(64):
        try:
            marker = cur / "manifest.json"
            if marker.is_file():
                try:
                    obj = json.loads(marker.read_text(encoding="utf-8"))
                except Exception:
                    obj = None
                if isinstance(obj, dict) and obj.get("kind") in (
                        "literaturehub-backup",
                        "literaturehub-migration-backup"):
                    return True
                if _file_exists(cur / "database.db"):
                    return True
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        except OSError:
            break
    return False


def _sqlite_ro_uri(path: Path | str, *, immutable: bool = False) -> str:
    s = pathnorm.strip_long_prefix(str(path))
    p = Path(s)
    if not p.is_absolute():
        p = Path(os.path.abspath(s))
    uri = p.as_uri()
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{uri}?{query}"


def _open_readonly(path: Path | str, *, immutable: bool = False) -> sqlite3.Connection:
    """Open with SQLite's URI read-only mode (never a read-write handle)."""
    conn = sqlite3.connect(_sqlite_ro_uri(path, immutable=immutable),
                           uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _open_precheck(db_path: Path):
    """Read-only connection for pre-migration checks without side effects.

    A read-write ``sqlite3.connect`` followed by ``PRAGMA query_only`` still
    opens the file for writing: on a WAL database, closing that handle may
    checkpoint the WAL and delete ``-wal``/``-shm`` before a non-v1 database
    is refused.  Use URI ``mode=ro&immutable=1`` for a sidecar-free file, and
    copy the complete file set to a private temporary directory when journal
    sidecars exist so SQLite recovery only ever touches the copy.
    """
    raw = pathnorm.strip_long_prefix(str(db_path))
    sidecars = [raw + suffix for suffix in ("-wal", "-shm", "-journal")]
    if not any(_file_exists(Path(p)) for p in sidecars):
        conn = _open_readonly(db_path, immutable=True)
        try:
            yield conn
        finally:
            conn.close()
        return
    tmpdir = Path(tempfile.mkdtemp(prefix="lithub-precheck-"))
    try:
        name = Path(raw).name
        copy_db = tmpdir / name
        for suffix in ("", "-wal", "-shm", "-journal"):
            src = Path(raw + suffix)
            if not _file_exists(src):
                continue
            shutil.copy2(str(_io_path(src)),
                         str(_io_path(tmpdir / (name + suffix))))
        conn = sqlite3.connect(str(copy_db), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=30000")
            yield conn
        finally:
            conn.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _is_v2(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or str(row[0]) != str(v2schema.SCHEMA_VERSION):
            return False
        objs = {r[0]: r[1] for r in conn.execute(
            "SELECT name, type FROM sqlite_master WHERE name IN "
            "('assets','asset_origins','paper_assets','asset_components',"
            "'asset_operations','schema_migrations','files','files_legacy',"
            "'asset_index_state','paper_index_status')")}
        return (objs.get("assets") == "table"
                and objs.get("files") == "view"
                and objs.get("files_legacy") == "table"
                and objs.get("asset_index_state") == "table"
                and objs.get("paper_index_status") == "table")
    except sqlite3.DatabaseError:
        return False


def _ensure_v2_legacy_tables(conn: sqlite3.Connection) -> None:
    """Inside the migration transaction: create missing old support tables
    (very old backups) and add the 2.0-a.2 merge/tag columns explicitly.

    Never run outside the migration transaction - the backup snapshot is
    taken before these ALTERs.
    """
    objs = {str(r[0]): str(r[1]) for r in conn.execute(
        "SELECT name, type FROM sqlite_master WHERE type IN ('table','view')")}
    for name, sql in v2schema.SUPPORT_TABLES_SQL.items():
        if objs.get(name) != "table":
            conn.execute(sql)
    for sql in v2schema.TASK_SCHEMA_SQL + v2schema.TOOL_SCHEMA_SQL:
        conn.execute(sql)
    # Explicit columns on tables that may already exist from v1.
    mcols = {r[1] for r in conn.execute("PRAGMA table_info(merge_log)")}
    for col, decl in v2schema.MERGE_LOG_COLUMNS.items():
        if col not in mcols:
            conn.execute(f"ALTER TABLE merge_log ADD COLUMN {col} {decl}")
    tcols = {r[1] for r in conn.execute("PRAGMA table_info(paper_tags)")}
    if "source" not in tcols:
        conn.execute("ALTER TABLE paper_tags ADD COLUMN source TEXT NOT NULL "
                     "DEFAULT 'legacy'")
    if "source_ref" not in tcols:
        conn.execute("ALTER TABLE paper_tags ADD COLUMN source_ref TEXT")
    # Existing links are never attributed to a merge.
    conn.execute("UPDATE paper_tags SET source='legacy' "
                 "WHERE source IS NULL OR source=''")


def _init_index_state(conn: sqlite3.Connection, ts: str) -> None:
    """Honest initial state after the asset backfill: bytes were verified in
    the shadow validation, paper FTS rows were NOT rebuilt from links yet."""
    conn.execute(
        "INSERT INTO asset_index_state(asset_id, state, indexed_sha256, "
        "indexed_at, body_sha256, body_chars, error, updated_at) "
        "SELECT asset_id, "
        "CASE WHEN status='missing' THEN 'missing' "
        "     WHEN status='error' THEN 'error' ELSE 'indexed' END, "
        "CASE WHEN status='available' THEN sha256 ELSE NULL END, "
        "CASE WHEN status='available' THEN ? ELSE NULL END, '', 0, '', ? "
        "FROM assets WHERE asset_id NOT IN (SELECT asset_id FROM asset_index_state)",
        (ts, ts))
    empty_sha = hashlib.sha256(b"").hexdigest()
    empty_key = hashlib.sha256(json.dumps(
        {"v": 1, "limit": 400000, "sources": []}, ensure_ascii=False,
        sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    papers = [int(r[0]) for r in conn.execute("SELECT id FROM papers")]
    for pid in papers:
        has_md = conn.execute(
            "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.paper_id=? AND a.kind='md' AND pa.search_enabled=1 "
            "AND pa.status<>'superseded' LIMIT 1", (pid,)).fetchone()
        old_body = ""
        try:
            row = conn.execute("SELECT md_body FROM papers_fts WHERE papers_id=? "
                               "ORDER BY rowid LIMIT 1", (pid,)).fetchone()
            old_body = (row[0] or "") if row else ""
        except sqlite3.DatabaseError:
            old_body = ""
        body_status = "stale" if (has_md or old_body) else "missing"
        body_sha = hashlib.sha256(old_body.encode("utf-8")).hexdigest()
        source_key = empty_key if body_status == "missing" else ""
        conn.execute(
            "INSERT INTO paper_index_status(paper_id, metadata_status, "
            "body_status, body_sha256, body_chars, body_source_key, updated_at) "
            "VALUES(?, 'stale', ?, ?, ?, ?, ?) "
            "ON CONFLICT(paper_id) DO NOTHING",
            (pid, body_status, body_sha, len(old_body), source_key, ts))


def _schema_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row[0]) if row else 0
    except (sqlite3.DatabaseError, ValueError, TypeError):
        return 0


def _file_object_type(conn: sqlite3.Connection) -> str | None:
    try:
        row = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='files'").fetchone()
    except sqlite3.DatabaseError:
        return None
    return str(row[0]) if row else None


def _v1_schema_errors(conn: sqlite3.Connection) -> list[str]:
    """Validate that a non-empty database is a LiteratureHub v1 library
    before any backup directory or write is created."""
    errors: list[str] = []
    try:
        objs = {str(r[0]): str(r[1]) for r in conn.execute(
            "SELECT name, type FROM sqlite_master "
            "WHERE name IN ('files','papers','meta')")}
    except sqlite3.DatabaseError as e:
        return [f"not a readable SQLite database: {e}"]
    if objs.get('meta') != 'table':
        errors.append("not a LiteratureHub library: meta table is missing")
    else:
        mcols = {r[1] for r in conn.execute("PRAGMA table_info(meta)")}
        missing_m = [c for c in ("key", "value") if c not in mcols]
        if missing_m:
            errors.append("not a LiteratureHub library: meta table "
                          "missing columns: " + ", ".join(missing_m))
    if objs.get('files') != 'table':
        errors.append('legacy files table is missing')
    else:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
        core = ("id", "paper_id", "kind", "path", "rel_path", "sha256",
                "size", "mtime", "status", "created_at")
        missing = [c for c in core if c not in cols]
        if missing:
            errors.append("not a LiteratureHub library: legacy files table "
                          "missing columns: " + ", ".join(missing))
    if objs.get('papers') != 'table':
        errors.append("not a LiteratureHub library: papers table is missing")
    else:
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(papers)")}
        # ``kind`` is optional here: very old v1 backups predate it and it is
        # added with default 'article' inside the migration transaction.
        paper_core = ("id", "import_root", "folder", "title", "year", "journal",
                      "volume", "issue", "pages", "doi", "doi_normalized",
                      "abstract", "keywords", "notes", "pdf_status",
                      "md_status", "created_at", "updated_at")
        missing_p = [c for c in paper_core if c not in pcols]
        if missing_p:
            errors.append("not a LiteratureHub library: papers table "
                          "missing columns: " + ", ".join(missing_p))
    return errors


def _initialize_v1_if_empty(db_path: Path) -> bool:
    """Create schema v1 ONLY for a missing or zero-byte database.

    A non-empty database without the legacy ``files`` table is NOT a
    LiteratureHub library: refuse instead of modifying it (never mutate a
    foreign SQLite file, and never do so before the backup)."""
    if db_path.exists() and db_path.stat().st_size > 0:
        return False
    from .. import db as db_module
    # Direct sqlite3 connection: this module is whitelisted for raw
    # connections (see tests/test_architecture.py) and is the explicit
    # migration path (callers hold the bootstrap write lease in normal use).
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        conn.executescript(db_module._SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', '1')")
        conn.commit()
    finally:
        conn.close()
    return True


def _sqlite_backup_to(src: sqlite3.Connection, tmp: Path) -> None:
    dst = sqlite3.connect(str(tmp), timeout=30)
    try:
        src.backup(dst)
        # leave the backup as a clean single-file rollback-journal DB
        try:
            dst.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.DatabaseError:
            pass
        dst.commit()
    finally:
        dst.close()


def _backup_sqlite(src_path: Path, dst_path: Path) -> None:
    """Consistent single-file backup through SQLite's Online Backup API.

    The source database and its journal sidecars are never opened in place
    when sidecars exist: the complete file set is copied into a private
    temporary directory first, so SQLite WAL recovery can never modify the
    source ``-shm``/``-wal`` files.  A sidecar-free source is opened through
    URI ``mode=ro&immutable=1`` (strictly read-only).
    """
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst_path.with_name(dst_path.name + ".tmp")
    for p in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"),
              Path(str(tmp) + "-journal")):
        try:
            p.unlink()
        except OSError:
            pass
    raw = pathnorm.strip_long_prefix(str(src_path))
    sidecars = [Path(raw + s) for s in ("-wal", "-shm", "-journal")]
    if any(_file_exists(p) for p in sidecars):
        tmpdir = Path(tempfile.mkdtemp(prefix="lithub-backup-src-"))
        try:
            name = Path(raw).name
            copy_db = tmpdir / name
            for suffix in ("", "-wal", "-shm", "-journal"):
                sp = Path(raw + suffix)
                if _file_exists(sp):
                    shutil.copy2(str(_io_path(sp)),
                                 str(_io_path(tmpdir / (name + suffix))))
            src = sqlite3.connect(str(copy_db), timeout=30)
            try:
                src.execute("PRAGMA busy_timeout=30000")
                _sqlite_backup_to(src, tmp)
            finally:
                src.close()
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    else:
        src = _open_readonly(src_path, immutable=True)
        try:
            _sqlite_backup_to(src, tmp)
        finally:
            src.close()
    os.replace(tmp, dst_path)


def _relative_storage(storage_path: str, root: Path) -> str:
    """POSIX path relative to root when inside root, else the raw path."""
    s = pathnorm.strip_long_prefix(storage_path)
    r = pathnorm.strip_long_prefix(str(root))
    try:
        ps = Path(s)
        pr = Path(r)
        rel = ps.relative_to(pr)
        return rel.as_posix()
    except (ValueError, OSError):
        # Windows paths compare case-insensitively; try a casefolded prefix.
        sc = s.replace("\\", "/").casefold().rstrip("/")
        rc = r.replace("\\", "/").casefold().rstrip("/")
        if sc == rc:
            return "."
        if sc.startswith(rc + "/"):
            return s.replace("\\", "/")[len(rc) + 1:]
        return storage_path


def _managed_candidates(row: sqlite3.Row, root: Path) -> list[Path]:
    kind = str(row["kind"] or "other")
    raw = str(row["path"] or "")
    candidates: list[Path] = []
    managed_name = row["managed_name"] if "managed_name" in row.keys() else None
    if managed_name:
        # Old managed_v2 resolved managed_name with Path(name).name (flat title
        # file under data/library or data/mineru).
        name = Path(str(managed_name)).name
        if kind == "pdf":
            candidates.append(root / "data" / "library" / name)
        elif kind == "md":
            candidates.append(root / "data" / "mineru" / name)
        else:
            candidates.append(root / "data" / "library" / name)
            candidates.append(root / "data" / "mineru" / name)
    if raw:
        # A raw path that already lives under a managed root is the storage
        # location itself (phase-8 uploads).
        try:
            rp = pathnorm.strip_long_prefix(raw)
            root_lib = pathnorm.normalize_abs_path(root / "data" / "library")
            root_md = pathnorm.normalize_abs_path(root / "data" / "mineru")
            # use absolute path key preserving basename but not resolving links
            source = Path(rp)
            if not source.is_absolute() and not source.drive and not source.anchor:
                source = root / source
            raw_abs = pathnorm.normalize_abs_path(source)
            if (source.is_absolute() and ".." not in source.parts and
                    (raw_abs.startswith(root_lib + "/") or raw_abs.startswith(root_md + "/"))):
                candidates.append(source)
        except Exception:
            pass
    # de-duplicate while preserving order
    out, seen = [], set()
    for c in candidates:
        k = pathnorm.normalize_abs_path(c)
        if k not in seen:
            seen.add(k)
            out.append(c)
    return out


def _locate_storage(row: sqlite3.Row, root: Path) -> dict[str, Any]:
    """Resolve what the old row's storage is without guessing names."""
    raw = str(row["path"] or "")
    kind = str(row["kind"] or "other")
    managed_avail: Path | None = None
    for cand in _managed_candidates(row, root):
        if _file_exists(cand):
            managed_avail = cand
            break
    if managed_avail is not None:
        return {"storage_path": str(managed_avail), "managed": True,
                "available": True, "managed_path": str(managed_avail),
                "raw": raw}
    if raw and _file_exists(raw):
        return {"storage_path": raw, "managed": False,
                "available": True, "managed_path": None, "raw": raw}
    # Missing: do not guess a same-named sibling.  If an old managed_name
    # exists, remember it as the intended managed origin even though absent.
    intended = None
    mn = row["managed_name"] if "managed_name" in row.keys() else None
    if mn:
        name = Path(str(mn)).name
        base = root / ("data/mineru" if kind == "md" else "data/library") / name
        intended = str(base)
    return {"storage_path": raw, "managed": False, "available": False,
            "managed_path": intended, "raw": raw}


def _expected_kind(raw_kind: Any) -> str:
    k = str(raw_kind or "").lower()
    return k if k in ("pdf", "md", "image", "layout", "source_name", "other") \
        else "other"


def _host_kind(raw_kind: Any) -> str:
    """The file view keeps legacy columns exact; this is the asset kind."""
    return _expected_kind(raw_kind)


def _primary_link_map(rows: list[sqlite3.Row]) -> dict[tuple[int, str], int]:
    """(paper_id, kind) -> legacy row id chosen as role='primary'.

    Matches old ``get_file`` semantics: the lowest legacy id for that kind.
    PDF version conflicts may have several rows; only the first is primary.
    """
    out: dict[tuple[int, str], int] = {}
    for r in rows:
        key = (int(r["paper_id"]), str(r["kind"] or "other"))
        if key not in out:
            out[key] = int(r["id"])
    return out


def _origin_primary(storage_path: str, origin_raw: str) -> int:
    return 1 if pathnorm.normalize_abs_path(storage_path) == \
        pathnorm.normalize_abs_path(origin_raw) else 0


def _add_origin(c: sqlite3.Connection, asset_id: str, kind: str, raw: str,
                is_primary: int, ts: str,
                warnings: list[str]) -> None:
    if not raw:
        return
    norm = pathnorm.normalize_abs_path(raw)
    if not norm:
        norm = raw.casefold()
    c.execute(
        "INSERT OR IGNORE INTO asset_origins(asset_id, origin_kind, path_raw, "
        "path_norm, is_primary, active, created_at) VALUES(?,?,?,?,?,1,?)",
        (asset_id, kind, raw, norm, int(is_primary), ts))


def _validate_shadow(c: sqlite3.Connection, rows: list[sqlite3.Row],
                     asset_meta: dict[str, dict], root: Path,
                     warnings: list[str]) -> dict[str, Any]:
    errors: list[str] = []
    link_count = int(c.execute(
        "SELECT COUNT(*) FROM paper_assets WHERE legacy_file_id IS NOT NULL"
    ).fetchone()[0])
    if link_count != len(rows):
        errors.append(
            f"shadow link count {link_count} != legacy files {len(rows)}")
    distinct_legacy = int(c.execute(
        "SELECT COUNT(DISTINCT legacy_file_id) FROM paper_assets "
        "WHERE legacy_file_id IS NOT NULL").fetchone()[0])
    if distinct_legacy != len(rows):
        errors.append(
            f"shadow distinct legacy_file_id {distinct_legacy} != {len(rows)}")
    fks = _fk_errors(c)
    if fks:
        errors.append(f"foreign_key_check failed: {fks[:5]}")
    hash_cache: dict[str, str] = {}
    size_cache: dict[str, int] = {}
    for r in rows:
        lid = int(r["id"])
        row = c.execute(
            "SELECT pa.legacy_file_id, pa.paper_id, pa.asset_id, a.sha256, "
            "a.size, a.kind, a.status, a.storage_rel, a.origin_path "
            "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.legacy_file_id=?", (lid,)).fetchone()
        if not row:
            errors.append(f"legacy file {lid} has no paper_assets link")
            continue
        if int(row["paper_id"]) != int(r["paper_id"]):
            errors.append(f"legacy file {lid}: paper_id mismatch")
        exp_kind = _host_kind(r["kind"])
        if row["kind"] != exp_kind:
            errors.append(f"legacy file {lid}: kind {row['kind']} != {exp_kind}")
        if row["sha256"] != str(r["sha256"]):
            errors.append(f"legacy file {lid}: sha256 mismatch")
        if int(row["size"]) != int(r["size"]):
            errors.append(f"legacy file {lid}: size mismatch")
        orig_norm = pathnorm.normalize_abs_path(str(r["path"]))
        o = c.execute(
            "SELECT 1 FROM asset_origins WHERE asset_id=? AND path_norm=? LIMIT 1",
            (row["asset_id"], orig_norm)).fetchone()
        if not o:
            errors.append(f"legacy file {lid}: original origin missing")
        # verify existing storage files' size + sha (do not guess missing ones)
        meta = asset_meta.get(row["asset_id"]) or {}
        storage = meta.get("verify_path") or meta.get("storage_path") or str(row["origin_path"])
        if row["status"] == "available":
            if not _file_exists(storage):
                errors.append(
                    f"asset {row['asset_id']}: status available but storage "
                    f"missing: {storage}")
                continue
            st = _file_stat(storage)
            if st is not None and st.st_size != int(row["size"]):
                errors.append(
                    f"asset {row['asset_id']}: disk size {st.st_size} != "
                    f"row size {row['size']} ({storage})")
            elif st is not None:
                key = pathnorm.normalize_abs_path(storage)
                if key not in hash_cache:
                    try:
                        hash_cache[key] = _sha256_file(storage)
                    except OSError as e:
                        errors.append(f"asset {row['asset_id']}: unreadable "
                                      f"storage ({e})")
                        continue
                if hash_cache[key] != str(row["sha256"]):
                    errors.append(
                        f"asset {row['asset_id']}: disk sha256 != row sha256 "
                        f"({storage})")
        elif row["status"] == "missing" and not meta.get("offline"):
            if _file_exists(storage):
                errors.append(
                    f"asset {row['asset_id']}: status missing but file exists: "
                    f"{storage}")
    return {"ok": not errors, "errors": errors,
            "legacy_files": len(rows), "links": link_count}


def _validate_switched(c: sqlite3.Connection,
                       legacy_digest: str) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if _file_object_type(c) != "view":
        errors.append("files is not a view after switch")
    legacy_now = _legacy_files_digest(c)
    if legacy_digest and legacy_now != legacy_digest:
        errors.append("files_legacy rows changed during migration")
    # View must be exactly the legacy rows immediately after the switch.
    try:
        diff1 = int(c.execute(
            f"SELECT COUNT(*) FROM (SELECT {v2schema.VIEW_COLUMNS} FROM files "
            f"EXCEPT SELECT {v2schema.VIEW_COLUMNS} FROM files_legacy)"
        ).fetchone()[0])
        diff2 = int(c.execute(
            f"SELECT COUNT(*) FROM (SELECT {v2schema.VIEW_COLUMNS} FROM files_legacy "
            f"EXCEPT SELECT {v2schema.VIEW_COLUMNS} FROM files)"
        ).fetchone()[0])
        if diff1 or diff2:
            errors.append(f"files view differs from files_legacy "
                          f"(view-extra={diff1}, legacy-extra={diff2})")
    except sqlite3.DatabaseError as e:
        errors.append(f"files view check failed: {e}")
    n_view = int(c.execute("SELECT COUNT(*) FROM files").fetchone()[0])
    n_legacy = int(c.execute("SELECT COUNT(*) FROM files_legacy").fetchone()[0])
    if n_view != n_legacy:
        errors.append(f"files view count {n_view} != files_legacy {n_legacy}")
    fks = _fk_errors(c)
    if fks:
        errors.append(f"foreign_key_check after switch failed: {fks[:5]}")
    # 2.0-a.2 state tables must be populated and consistent.
    n_papers = int(c.execute("SELECT COUNT(*) FROM papers").fetchone()[0])
    n_pis = int(c.execute("SELECT COUNT(*) FROM paper_index_status").fetchone()[0])
    if n_pis != n_papers:
        errors.append(f"paper_index_status rows {n_pis} != papers {n_papers}")
    n_assets = int(c.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
    n_ais = int(c.execute("SELECT COUNT(*) FROM asset_index_state").fetchone()[0])
    if n_ais != n_assets:
        errors.append(f"asset_index_state rows {n_ais} != assets {n_assets}")
    bad_idx = int(c.execute(
        "SELECT COUNT(*) FROM asset_index_state ais JOIN assets a "
        "ON a.asset_id=ais.asset_id WHERE ais.state='indexed' AND "
        "(ais.indexed_sha256 IS NULL OR ais.indexed_sha256<>a.sha256)"
    ).fetchone()[0])
    if bad_idx:
        errors.append(f"{bad_idx} asset_index_state rows have indexed_sha256 != sha256")
    bad_src = int(c.execute(
        "SELECT COUNT(*) FROM paper_tags WHERE source IS NULL OR source=''"
    ).fetchone()[0])
    if bad_src:
        errors.append(f"{bad_src} paper_tags rows have no source")
    ml_cols = {r[1] for r in c.execute("PRAGMA table_info(merge_log)")}
    missing_ml = [col for col in v2schema.MERGE_LOG_COLUMNS if col not in ml_cols]
    if missing_ml:
        errors.append("merge_log missing columns: " + ", ".join(missing_ml))
    return {"ok": not errors, "errors": errors, "warnings": warnings,
            "files_view_rows": n_view, "files_legacy_rows": n_legacy,
            "paper_index_status_rows": n_pis,
            "asset_index_state_rows": n_ais}, errors


def _make_manifest(migration_id: str, db_path: Path, backup_path: Path,
                   counts: dict[str, int], source_sha: str,
                   backup_sha: str, legacy_digest: str, papers_digest: str,
                   warnings: list[str], root: Path) -> dict[str, Any]:
    return {
        "manifest_version": 1,
        "kind": "literaturehub-migration-backup",
        "migration_id": migration_id,
        "migration": "v1_to_v2_assets",
        "created_at": _now(),
        "status": "in_progress",
        "source_db": str(db_path),
        "source_db_sha256": source_sha,
        "source_db_size": db_path.stat().st_size if db_path.is_file() else 0,
        "root": str(root),
        "backup_file": backup_path.name,
        "backup_path": str(backup_path),
        "backup_sha256": backup_sha,
        "backup_size": backup_path.stat().st_size,
        "schema_version_before": 1,
        "schema_version_after": 2,
        "sqlite_version": sqlite3.sqlite_version,
        "tables": counts,
        "papers": counts.get("papers"),
        "files": counts.get("files"),
        "counts": counts,
        "legacy_files_rows_sha256": legacy_digest,
        "papers_rows_sha256": papers_digest,
        "warnings": warnings,
        "errors": [],
    }


def _create_shadow(c: sqlite3.Connection) -> None:
    for stmt in v2schema.SHADOW_STATEMENTS:
        c.execute(stmt)


def _backfill(c: sqlite3.Connection, rows: list[sqlite3.Row], root: Path,
              warnings: list[str], *, copy_target: Path | None = None) -> dict[str, dict]:
    primary = _primary_link_map(rows)
    asset_by_key: dict[tuple[str, str, str], str] = {}
    asset_meta: dict[str, dict] = {}
    ts = _now()
    # First pass: assets, origins, links.
    row_asset: dict[int, str] = {}
    for r in rows:
        lid = int(r["id"])
        kind = _host_kind(r["kind"])
        if copy_target is None:
            loc = _locate_storage(r, root)
        else:
            # A recovery copy can verify only its staged managed files.
            # Never stat a legacy external drive or contact a network share.
            raw_path = str(r["path"] or "")
            loc = dict(storage_path=raw_path, managed=False, available=False,
                       managed_path=None, offline=True)
            for candidate in _managed_candidates(r, copy_target):
                rel = Path(pathnorm.strip_long_prefix(str(candidate))).relative_to(copy_target)
                if ".." in rel.parts:
                    raise MigrationError("Invalid managed recovery path")
                if _file_exists(root / rel):
                    loc = dict(storage_path=str(candidate), managed=True, available=True,
                               managed_path=str(candidate), verify_path=str(root / rel))
                    break
        sha = str(r["sha256"] or "")
        size = int(r["size"] or 0)
        storage = str(loc["storage_path"] or "")
        raw = str(r["path"] or "")
        created = str(r["created_at"] or ts)
        mtime = str(r["mtime"] or "")
        status = "available" if loc["available"] else "missing"
        merge_key = None
        if loc["managed"] and loc["managed_path"]:
            merge_key = (
                pathnorm.normalize_abs_path(loc["managed_path"]), sha, kind)
        if merge_key and merge_key in asset_by_key:
            aid = asset_by_key[merge_key]
            meta = asset_meta[aid]
            # same resolved managed path + sha: origin list grows, bytes stay
            _add_origin(c, aid, "original", raw,
                        _origin_primary(meta["storage_path"], raw), ts,
                        warnings)
            if loc["managed_path"]:
                _add_origin(c, aid, "managed", str(loc["managed_path"]),
                            _origin_primary(meta["storage_path"],
                                            str(loc["managed_path"])), ts,
                            warnings)
        else:
            aid = f"a1_{lid:08d}"
            asset_by_key[merge_key] = aid if merge_key else aid
            asset_meta[aid] = {
                "asset_id": aid, "sha256": sha, "kind": kind, "size": size,
                "storage_path": storage, "origin_path": raw,
                "storage_rel": _relative_storage(storage, copy_target or root),
                "verify_path": loc.get("verify_path"), "offline": loc.get("offline", False),
                "source": "legacy_migration", "status": status,
                "first_legacy_id": lid,
            }
            c.execute(
                "INSERT INTO assets(asset_id, sha256, kind, size, storage_rel, "
                "origin_path, source, status, created_at, updated_at, mtime) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (aid, sha, kind, size,
                 asset_meta[aid]["storage_rel"], raw, "legacy_migration",
                 status, created, ts, mtime))
            _add_origin(c, aid, "original", raw,
                        _origin_primary(storage, raw), ts, warnings)
            if loc["managed_path"] and (
                    pathnorm.normalize_abs_path(str(loc["managed_path"])) !=
                    pathnorm.normalize_abs_path(raw)):
                _add_origin(c, aid, "managed", str(loc["managed_path"]),
                            _origin_primary(storage,
                                            str(loc["managed_path"])), ts,
                            warnings)
        row_asset[lid] = aid
        pkey = (int(r["paper_id"]), str(r["kind"] or "other"))
        if kind in ("pdf", "md"):
            role = "primary" if primary.get(pkey) == lid else "supplement"
        else:
            role = "supplement"
        status_link = str(r["status"] or "indexed")
        if status_link not in ("indexed", "duplicate", "ignored"):
            status_link = "indexed"
        rel_path = str(r["rel_path"] or "")
        # Preserve the legacy rel_path byte-for-byte: old rows can contain
        # Windows backslashes / trailing dots / non-NFC text and the files
        # view exposes this column 1:1 against files_legacy.  Normalising it
        # here would make the post-switch view validation fail on valid data.
        try:
            pathnorm.normalize_rel_path(rel_path, label="rel_path")
        except pathnorm.PathValidationError as e:
            warnings.append(f"legacy file {lid}: rel_path kept raw ({e})")
        c.execute(
            "INSERT INTO paper_assets(link_id, legacy_file_id, paper_id, "
            "asset_id, role, search_enabled, status, rel_path, created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (lid, lid, int(r["paper_id"]), aid, role,
             1 if kind == "md" else 0, status_link, rel_path, created))
    # Second pass: attach image/layout/source/other components under the
    # paper's primary MD asset (when there is one).
    md_by_paper: dict[int, str] = {}
    for r in rows:
        if str(r["kind"] or "") == "md" and primary.get(
                (int(r["paper_id"]), "md")) == int(r["id"]):
            md_by_paper[int(r["paper_id"])] = row_asset[int(r["id"])]
    ordinals: dict[tuple[str, str], int] = {}
    for r in rows:
        kind = str(r["kind"] or "")
        if kind in ("pdf", "md"):
            continue
        pid = int(r["paper_id"])
        parent = md_by_paper.get(pid)
        if not parent:
            continue
        rel_raw = str(r["rel_path"] or "")
        try:
            rel = pathnorm.normalize_rel_path(rel_raw, label="rel_path")
        except pathnorm.PathValidationError as e:
            warnings.append(f"legacy file {r['id']}: component skipped ({e})")
            continue
        key = pathnorm.path_key(rel)
        relation = kind if kind in ("image", "layout", "source_name") else "other"
        # collision check: component table unique(parent, relation, path_key)
        existing = c.execute(
            "SELECT relative_path FROM asset_components WHERE parent_asset_id=? "
            "AND relation=? AND path_key=?", (parent, relation, key)).fetchone()
        if existing:
            if existing[0] != rel:
                raise MigrationError(
                    f"path collision in legacy components: {rel!r} vs "
                    f"{existing[0]!r}")
            continue
        ord_ = ordinals.get((parent, relation), 0)
        ordinals[(parent, relation)] = ord_ + 1
        try:
            c.execute(
                "INSERT INTO asset_components(parent_asset_id, child_asset_id, "
                "relation, ordinal, relative_path, path_key, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (parent, row_asset[int(r["id"])], relation, ord_, rel, key,
                 str(r["created_at"] or ts)))
        except sqlite3.IntegrityError as e:
            raise MigrationError(f"component insert failed for {rel!r}: {e}")
    return asset_meta


def _has_api_clients(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_clients'"
        ).fetchone() is not None
    except sqlite3.DatabaseError:
        return False


def _has_tables(conn: sqlite3.Connection, names: tuple[str, ...]) -> bool:
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN (%s)"
            % ",".join("?" for _ in names), names).fetchall()
        return {str(r[0]) for r in rows} >= set(names)
    except sqlite3.DatabaseError:
        return False


def _has_task_tables(conn: sqlite3.Connection) -> bool:
    return _has_tables(conn, v2schema.TASK_TABLES)


def _has_tool_tables(conn: sqlite3.Connection) -> bool:
    if not _has_tables(conn, v2schema.TOOL_TABLES):
        return False
    try:
        trg = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name IN "
            "('tool_invocations_no_update','tool_invocations_no_delete')")}
        return trg == {"tool_invocations_no_update",
                       "tool_invocations_no_delete"}
    except sqlite3.DatabaseError:
        return False


def _patch_v2_schema_group(db_path: Path, root: Path, backup_root: Path, *,
                           label: str, migration_name: str,
                           migration_prefix: str, statements: list[str],
                           report_key: str, allow_real_data: bool = False
                           ) -> dict[str, Any]:
    """Explicit backup-first v2 patch for one group of additive tables."""
    from ..maintenance import create_backup
    backup = create_backup(
        db_path, root=root, backup_dir=backup_root, label=label,
        include_assets=True, allow_real_data=allow_real_data)
    if not backup.get("ok"):
        return {"ok": False, "status": backup.get("status") or "failed",
                "errors": [f"pre-patch backup failed: {e}"
                           for e in (backup.get("errors") or ["unknown error"])],
                "backup": backup, "db_path": str(db_path)}
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            raise MigrationError(f"database is locked by another writer: {e}")
        try:
            if not _is_v2(conn):
                raise MigrationError("database is no longer schema v2")
            for stmt in statements:
                conn.execute(stmt)
            ts = _now()
            migration_id = (migration_prefix + "-"
                            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                            + "-" + uuid.uuid4().hex[:8])
            report = {
                "ok": True, "status": "migrated", "migration_id": migration_id,
                "migration": migration_name, "created_at": ts,
                "db_path": str(db_path), "root": str(root),
                "backup_dir": backup.get("backup_dir"),
                "backup_path": backup.get("backup_path"),
                "manifest_path": backup.get("manifest_path"),
                "manifest_sha256": backup.get("manifest_sha256"),
                "backup_sha256": backup.get("backup_sha256"),
                "schema_version_before": 2, "schema_version_after": 2,
                report_key: "created",
            }
            conn.execute(
                "INSERT INTO schema_migrations(migration_id, from_version, "
                "to_version, applied_at, backup_path, manifest_path, "
                "backup_sha256, report_json) VALUES(?,?,?,?,?,?,?,?)",
                (migration_id, 2, 2, ts, backup.get("backup_dir"),
                 backup.get("manifest_path"), backup.get("backup_sha256"),
                 json.dumps(report, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), default=str)))
            conn.execute("COMMIT")
            return report
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
    except Exception as e:
        return {"ok": False, "status": "failed",
                "errors": [f"v2 {migration_name} patch failed: "
                           f"{type(e).__name__}: {e}"],
                "backup": {k: backup.get(k) for k in
                           ("ok", "status", "backup_dir", "manifest_path",
                            "backup_sha256", "manifest_sha256")},
                "db_path": str(db_path)}
    finally:
        conn.close()


def _patch_v2_tasks(db_path: Path, root: Path, backup_root: Path, *,
                    allow_real_data: bool = False) -> dict[str, Any]:
    """Backup-first patch adding the 2.0-b2 task center tables to a v2 db."""
    return _patch_v2_schema_group(
        db_path, root, backup_root, label="pre-v2-tasks",
        migration_name="v2_add_task_center", migration_prefix="v2-tasks",
        statements=v2schema.TASK_SCHEMA_SQL, report_key="task_tables",
        allow_real_data=allow_real_data)


def _patch_v2_ai_tools(db_path: Path, root: Path, backup_root: Path, *,
                       allow_real_data: bool = False) -> dict[str, Any]:
    """Backup-first patch adding the 2.0-b2 tool confirmation tables."""
    return _patch_v2_schema_group(
        db_path, root, backup_root, label="pre-v2-ai-tools",
        migration_name="v2_add_ai_tool_tables", migration_prefix="v2-ai-tools",
        statements=v2schema.TOOL_SCHEMA_SQL, report_key="tool_tables",
        allow_real_data=allow_real_data)


def _already_migrated_payload(conn: sqlite3.Connection, db_path: Path) -> dict[str, Any]:
    last = conn.execute(
        "SELECT migration_id, applied_at, backup_path, manifest_path, "
        "backup_sha256, report_json FROM schema_migrations "
        "ORDER BY id DESC LIMIT 1").fetchone()
    report_obj = None
    if last and last["report_json"]:
        try:
            report_obj = json.loads(last["report_json"])
        except (TypeError, ValueError):
            report_obj = None
    manifest_sha = None
    if last and last["manifest_path"]:
        try:
            if _file_exists(Path(last["manifest_path"])):
                manifest_sha = _sha256_file(last["manifest_path"])
        except OSError:
            manifest_sha = None
    if manifest_sha is None and isinstance(report_obj, dict):
        manifest_sha = report_obj.get("manifest_sha256")
    return {"ok": True, "status": "already_migrated",
            "migration_id": last["migration_id"] if last else None,
            "applied_at": last["applied_at"] if last else None,
            "backup_path": last["backup_path"] if last else None,
            "manifest_path": last["manifest_path"] if last else None,
            "backup_sha256": last["backup_sha256"] if last else None,
            "manifest_sha256": manifest_sha,
            "schema_version": 2,
            "report": report_obj}


def _patch_v2_api_clients(db_path: Path, root: Path, backup_root: Path, *,
                          allow_real_data: bool = False) -> dict[str, Any]:
    """Explicit backup-first v2 patch adding the api_clients table.

    Only reached from migrate_database() after the caller explicitly asked for
    migration on a schema-v2 database that lacks api_clients (pre-2.0-b1 v2
    libraries).  The database is backed up (maintenance.create_backup) before
    the table is created in a single transaction.
    """
    from ..maintenance import create_backup
    backup = create_backup(
        db_path, root=root, backup_dir=backup_root,
        label="pre-v2-api-clients", include_assets=True,
        allow_real_data=allow_real_data)
    if not backup.get("ok"):
        return {"ok": False, "status": backup.get("status") or "failed",
                "errors": [f"pre-patch backup failed: {e}"
                           for e in (backup.get("errors") or ["unknown error"])],
                "backup": backup, "db_path": str(db_path)}
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            raise MigrationError(f"database is locked by another writer: {e}")
        try:
            if not _is_v2(conn):
                raise MigrationError("database is no longer schema v2")
            if not _has_api_clients(conn):
                conn.execute(v2schema.SUPPORT_TABLES_SQL["api_clients"])
                conn.execute("CREATE INDEX IF NOT EXISTS idx_api_clients_token_hash "
                             "ON api_clients(token_hash)")
            ts = _now()
            migration_id = ("v2-api-clients-"
                            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                            + "-" + uuid.uuid4().hex[:8])
            report = {
                "ok": True, "status": "migrated", "migration_id": migration_id,
                "migration": "v2_add_api_clients", "created_at": ts,
                "db_path": str(db_path), "root": str(root),
                "backup_dir": backup.get("backup_dir"),
                "backup_path": backup.get("backup_path"),
                "manifest_path": backup.get("manifest_path"),
                "manifest_sha256": backup.get("manifest_sha256"),
                "backup_sha256": backup.get("backup_sha256"),
                "schema_version_before": 2, "schema_version_after": 2,
                "api_clients": "created",
            }
            conn.execute(
                "INSERT INTO schema_migrations(migration_id, from_version, "
                "to_version, applied_at, backup_path, manifest_path, "
                "backup_sha256, report_json) VALUES(?,?,?,?,?,?,?,?)",
                (migration_id, 2, 2, ts, backup.get("backup_dir"),
                 backup.get("manifest_path"), backup.get("backup_sha256"),
                 json.dumps(report, ensure_ascii=False, sort_keys=True,
                            separators=(",", ":"), default=str)))
            conn.execute("COMMIT")
            return report
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.DatabaseError:
                pass
            raise
    except Exception as e:
        return {"ok": False, "status": "failed",
                "errors": [f"v2 api_clients patch failed: "
                           f"{type(e).__name__}: {e}"],
                "backup": {k: backup.get(k) for k in
                           ("ok", "status", "backup_dir", "manifest_path",
                            "backup_sha256", "manifest_sha256")},
                "db_path": str(db_path)}
    finally:
        conn.close()


def migrate_database(db_path: Path | str, *, root: Path | str | None = None,
                     backup_dir: Path | str | None = None,
                     failpoint: str | None = None,
                     allow_real_data: bool = False,
                     _copy_target: Path | None = None) -> dict[str, Any]:
    """Run the explicit v1 -> v2 asset migration.

    * backs up through SQLite Online Backup into a new timestamped directory;
    * writes ``manifest.json`` with hashes/counts before touching the DB;
    * creates the v2 tables/backfills in a shadow phase, validates counts,
      FK, sha/size/disk presence, switches ``files`` to a read-only view and
      validates again;
    * all DDL/DML happens in one ``BEGIN IMMEDIATE`` transaction; any failure
      rolls the whole migration back.

    Returns a JSON-serialisable report (``ok`` / ``status`` / ``errors``).
    """
    db_path = Path(db_path)
    if _is_real_library(db_path) and not allow_real_data:
        return {"ok": False, "status": "refused",
                "errors": ["refusing to migrate the real data/library5r.db "
                           "without allow_real_data=True (manual step only)"],
                "db_path": str(db_path)}
    if not db_path.is_file():
        return {"ok": False, "status": "not_found",
                "code": "DB_NOT_FOUND",
                "errors": [f"database not found: {db_path}"],
                "db_path": str(db_path)}
    root_p = Path(root) if root is not None else _infer_root(db_path)
    root_p = root_p.resolve()
    backup_root = (Path(backup_dir) if backup_dir is not None
                   else root_p / "data" / "backups")
    if _inside_existing_backup_dir(backup_root):
        return {"ok": False, "status": "refused",
                "errors": ["refusing to write inside an existing backup "
                           "directory; pass its parent as backup_dir"],
                "db_path": str(db_path)}

    # Read-only pre-check (must not modify the database or create backups).
    need_init = False
    schema_errors: list[str] | None = None
    v2_api_patch = False
    v2_task_patch = False
    v2_tool_patch = False
    try:
        with _open_precheck(db_path) as conn:
            if _is_v2(conn):
                v2_api_patch = not _has_api_clients(conn)
                v2_task_patch = not _has_task_tables(conn)
                v2_tool_patch = not _has_tool_tables(conn)
                if not (v2_api_patch or v2_task_patch or v2_tool_patch):
                    return _already_migrated_payload(conn, db_path)
            elif _schema_version(conn) not in (0, 1):
                return {"ok": False, "status": "failed",
                        "errors": [f"unsupported schema_version "
                                   f"{_schema_version(conn)}"]}
            elif _file_object_type(conn) == "view":
                return {"ok": False, "status": "failed",
                        "errors": ["files is already a view but schema_version != 2"]}
            elif _file_object_type(conn) is None:
                if db_path.stat().st_size > 0:
                    return {"ok": False, "status": "failed",
                            "errors": ["not a LiteratureHub library: legacy files "
                                       "table is missing (database was not modified)"],
                            "db_path": str(db_path)}
                need_init = True
            else:
                schema_errors = _v1_schema_errors(conn)
    except (sqlite3.DatabaseError, OSError) as e:
        return {"ok": False, "status": "failed",
                "errors": [f"not a readable SQLite database: {e}"],
                "db_path": str(db_path)}
    if v2_api_patch or v2_task_patch or v2_tool_patch:
        patches: list[dict[str, Any]] = []
        if v2_api_patch:
            patches.append(_patch_v2_api_clients(
                db_path, root_p, backup_root,
                allow_real_data=allow_real_data))
        if v2_task_patch:
            patches.append(_patch_v2_tasks(
                db_path, root_p, backup_root,
                allow_real_data=allow_real_data))
        if v2_tool_patch:
            patches.append(_patch_v2_ai_tools(
                db_path, root_p, backup_root,
                allow_real_data=allow_real_data))
        failed = [p for p in patches if not p.get("ok")]
        if len(patches) == 1:
            return patches[0]
        if failed:
            return {**failed[0], "patches": patches}
        combined = dict(patches[-1])
        for p in patches:
            for key in ("api_clients", "task_tables", "tool_tables"):
                if key in p:
                    combined[key] = p[key]
        combined["patches"] = patches
        combined["migration_ids"] = [p.get("migration_id") for p in patches]
        return combined
    if need_init:
        if not _initialize_v1_if_empty(db_path):
            return {"ok": False, "status": "failed",
                    "errors": ["could not initialise empty database"]}
        try:
            with _open_precheck(db_path) as conn:
                schema_errors = _v1_schema_errors(conn)
        except (sqlite3.DatabaseError, OSError) as e:
            return {"ok": False, "status": "failed",
                    "errors": [f"not a readable SQLite database: {e}"],
                    "db_path": str(db_path)}
    if schema_errors:
        return {"ok": False, "status": "failed",
                "errors": schema_errors, "db_path": str(db_path)}
    backup_root.mkdir(parents=True, exist_ok=True)

    migration_id = ("mig-v2-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
                    + "-" + uuid.uuid4().hex[:8])
    mig_dir = backup_root / migration_id
    mig_dir.mkdir(parents=True, exist_ok=False)
    backup_path = mig_dir / "database.db"
    manifest_path = mig_dir / "manifest.json"
    report_path = mig_dir / "report.json"
    def published(path: Path) -> str:
        if _copy_target is None:
            return str(path)
        return str(_copy_target / path.relative_to(root_p))

    report: dict[str, Any] = {
        "ok": False, "status": "failed", "migration_id": migration_id,
        "created_at": _now(), "db_path": published(db_path), "root": published(root_p),
        "backup_path": published(backup_path), "manifest_path": published(manifest_path),
        "errors": [], "warnings": [], "validation": {},
    }

    def _write_failure_report(msg: str, manifest: dict | None = None) -> dict:
        report["ok"] = False
        report["status"] = "failed"
        report["errors"] = [msg]
        report["finished_at"] = _now()
        try:
            if manifest is not None:
                manifest["status"] = "failed"
                manifest["errors"] = [msg]
                manifest["finished_at"] = report["finished_at"]
                _atomic_write_json(manifest_path, manifest)
                # Recompute after the failure rewrite so report matches the
                # final manifest bytes on failure paths too.
                report["manifest_sha256"] = _sha256_file(manifest_path)
            _atomic_write_json(report_path, report)
        except OSError:
            pass
        return report

    # 1) consistent SQLite backup + manifest BEFORE any migration write.
    try:
        _backup_sqlite(db_path, backup_path)
    except Exception as e:
        return _write_failure_report(f"backup failed: {type(e).__name__}: {e}")
    try:
        bconn = _open_readonly(backup_path)
        try:
            counts_before = _table_counts(bconn)
            legacy_digest = _legacy_files_digest(bconn)
            papers_digest = _papers_digest(bconn)
            integrity = _integrity_lines(bconn)
            fatal_int, int_warn = _split_integrity(integrity)
        finally:
            bconn.close()
        source_sha = _sha256_file(db_path)
        backup_sha = _sha256_file(backup_path)
        manifest = _make_manifest(
            migration_id, db_path, backup_path, counts_before, source_sha,
            backup_sha, legacy_digest, papers_digest,
            [f"pre-migration integrity warning: {w}" for w in int_warn],
            root_p)
        manifest.update(root=published(root_p), source_db=published(db_path),
                        backup_path=published(backup_path))
        _atomic_write_json(manifest_path, manifest)
    except Exception as e:
        return _write_failure_report(f"manifest/backup verification failed: "
                                     f"{type(e).__name__}: {e}")

    report["backup_sha256"] = backup_sha
    report["manifest_sha256"] = _sha256_file(manifest_path)
    report["counts_before"] = counts_before

    # 2) migration transaction (shadow -> validate -> switch -> validate).
    wconn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    wconn.row_factory = sqlite3.Row
    warnings: list[str] = [f"pre-migration integrity warning: {w}"
                           for w in int_warn]
    try:
        wconn.execute("PRAGMA busy_timeout=30000")
        wconn.execute("PRAGMA foreign_keys=ON")
        try:
            wconn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as e:
            raise MigrationError(f"database is locked by another writer: {e}")
        if _is_v2(wconn):
            wconn.execute("ROLLBACK")
            return _write_failure_report("database was migrated concurrently",
                                         manifest)
        if _schema_version(wconn) not in (0, 1):
            raise MigrationError(
                f"unexpected schema_version {_schema_version(wconn)}")
        if _file_object_type(wconn) != "table":
            raise MigrationError("files is not a legacy table")
        # live must still match the backup snapshot
        live_counts = _table_counts(wconn)
        live_legacy = _legacy_files_digest(wconn)
        live_papers = _papers_digest(wconn)
        if (live_legacy != legacy_digest or live_papers != papers_digest or
                live_counts.get("papers") != counts_before.get("papers") or
                live_counts.get("files") != counts_before.get("files")):
            raise MigrationError(
                "source database changed between backup and migration lock; "
                "aborting instead of migrating a different state")
        existing_v2 = [r[0] for r in wconn.execute(
            "SELECT name FROM sqlite_master WHERE name IN "
            "('assets','asset_origins','paper_assets','asset_components',"
            "'asset_operations','schema_migrations','files_legacy')")]
        if existing_v2:
            raise MigrationError(f"partial v2 objects already exist: "
                                 f"{existing_v2}")
        # Normalise very old v1 tables (phase-5 columns) inside the same
        # transaction, AFTER the backup snapshot was taken.
        live_cols = {r[1] for r in wconn.execute("PRAGMA table_info(files)")}
        if "managed" not in live_cols:
            wconn.execute(
                "ALTER TABLE files ADD COLUMN managed INTEGER NOT NULL DEFAULT 0")
        if "managed_name" not in live_cols:
            wconn.execute("ALTER TABLE files ADD COLUMN managed_name TEXT")
        # Very old v1 backups may predate papers.kind (normally added lazily
        # by Database._open).  Normalise it in the same transaction after the
        # backup so a directly-migrated old backup is not left broken.
        live_paper_cols = {r[1] for r in wconn.execute(
            "PRAGMA table_info(papers)")}
        if "kind" not in live_paper_cols:
            wconn.execute(
                "ALTER TABLE papers ADD COLUMN kind TEXT NOT NULL "
                "DEFAULT 'article'")

        # ---- shadow phase -------------------------------------------------
        _ensure_v2_legacy_tables(wconn)
        _create_shadow(wconn)
        rows = [r for r in wconn.execute("SELECT * FROM files ORDER BY id")]
        asset_meta = _backfill(wconn, rows, root_p, warnings, copy_target=_copy_target)
        if failpoint == "after_shadow":
            raise MigrationError("injected failpoint: after_shadow")

        # ---- validate shadow ---------------------------------------------
        shadow_val = _validate_shadow(wconn, rows, asset_meta, root_p,
                                      warnings)
        if not shadow_val["ok"]:
            raise MigrationError("shadow validation failed: " +
                                 "; ".join(shadow_val["errors"][:5]))
        _init_index_state(wconn, _now())
        if failpoint == "after_validation":
            raise MigrationError("injected failpoint: after_validation")
        integrity_shadow = _integrity_lines(wconn)
        fatal_sh, warn_sh = _split_integrity(integrity_shadow)
        warnings.extend(f"shadow integrity warning: {w}" for w in warn_sh)
        if fatal_sh:
            raise MigrationError(f"shadow integrity_check failed: {fatal_sh[:5]}")

        # ---- switch phase -------------------------------------------------
        # Rebuild files_legacy WITHOUT the old FK ON DELETE CASCADE.  Merge
        # temporarily deletes the dropped paper; legacy rows must survive
        # until undo restores that paper, and the view gets ownership/status
        # from paper_assets.
        wconn.execute(v2schema.FILES_LEGACY_SQL)
        cols_sql = ", ".join(v2schema.LEGACY_FILE_COLUMNS)
        wconn.execute(
            f"INSERT INTO files_legacy({cols_sql}) "
            f"SELECT {cols_sql} FROM files")
        wconn.execute("DROP TABLE files")
        for stmt in v2schema.SWITCH_STATEMENTS:
            wconn.execute(stmt)
        # idempotent meta version update (old code used INSERT OR IGNORE)
        wconn.execute(
            "INSERT INTO meta(key, value) VALUES('schema_version', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        wconn.execute(
            "INSERT INTO meta(key, value) VALUES('assets_schema_version', '2') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value")
        switched, sw_errors = _validate_switched(wconn, legacy_digest)
        if not switched["ok"]:
            raise MigrationError("post-switch validation failed: " +
                                 "; ".join(sw_errors[:5]))
        if failpoint == "before_commit":
            raise MigrationError("injected failpoint: before_commit")

        counts_after = _table_counts(wconn)
        report.update({
            "ok": True, "status": "migrated",
            "schema_version_before": 1, "schema_version_after": 2,
            "counts_before": counts_before, "counts_after": counts_after,
            "assets": int(wconn.execute(
                "SELECT COUNT(*) FROM assets").fetchone()[0]),
            "paper_assets": int(wconn.execute(
                "SELECT COUNT(*) FROM paper_assets").fetchone()[0]),
            "legacy_links": int(wconn.execute(
                "SELECT COUNT(*) FROM paper_assets "
                "WHERE legacy_file_id IS NOT NULL").fetchone()[0]),
            "asset_origins": int(wconn.execute(
                "SELECT COUNT(*) FROM asset_origins").fetchone()[0]),
            "asset_components": int(wconn.execute(
                "SELECT COUNT(*) FROM asset_components").fetchone()[0]),
            "validation": {"shadow": shadow_val, "switched": switched,
                           "integrity_warnings": warnings},
            "warnings": warnings,
            "finished_at": _now(),
        })
        # Guarantee we never commit a broken schema.
        report_row = json.dumps(report, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), default=str)
        cur = wconn.execute(
            "INSERT INTO schema_migrations(migration_id, from_version, "
            "to_version, applied_at, backup_path, manifest_path, "
            "backup_sha256, report_json) VALUES(?,?,?,?,?,?,?,?)",
            (migration_id, 1, 2, report["finished_at"], published(backup_path),
             published(manifest_path), backup_sha, report_row))
        report["schema_migration_id"] = int(cur.lastrowid)
        wconn.execute(
            "INSERT INTO meta(key, value) VALUES('v2_migration_id', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (migration_id,))
        wconn.execute(
            "INSERT INTO meta(key, value) VALUES('v2_manifest_path', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (published(manifest_path),))
        # Store the final report row too (id already known now).
        final_json = json.dumps(report, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), default=str)
        wconn.execute("UPDATE schema_migrations SET report_json=? WHERE id=?",
                      (final_json, report["schema_migration_id"]))
        wconn.execute("COMMIT")
    except Exception as e:
        try:
            if wconn.in_transaction:
                wconn.execute("ROLLBACK")
        except sqlite3.DatabaseError:
            pass
        try:
            wconn.close()
        except Exception:
            pass
        msg = f"{type(e).__name__}: {e}"
        report["validation"] = {"warnings": warnings}
        return _write_failure_report(msg, manifest)

    try:
        wconn.close()
    except Exception:
        pass

    # 3) manifest/report finalisation (after commit; source DB already v2).
    try:
        manifest["status"] = "completed"
        manifest["finished_at"] = report["finished_at"]
        manifest["report_path"] = published(report_path)
        manifest["migration_report"] = {
            "status": report["status"],
            "assets": report["assets"],
            "paper_assets": report["paper_assets"],
            "legacy_links": report["legacy_links"],
            "counts_after": report["counts_after"],
        }
        _atomic_write_json(manifest_path, manifest)
        # Hash the FINAL manifest bytes (it is rewritten above).
        report["manifest_sha256"] = _sha256_file(manifest_path)
        try:
            fconn = sqlite3.connect(str(db_path), timeout=30)
            try:
                fconn.execute(
                    "UPDATE schema_migrations SET report_json=? WHERE id=?",
                    (json.dumps(report, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":"), default=str),
                     report["schema_migration_id"]))
                fconn.commit()
            finally:
                fconn.close()
        except sqlite3.DatabaseError as e:
            report["warnings"] = list(report.get("warnings") or []) + [
                f"post-commit schema_migrations report update failed: {e}"]
        _atomic_write_json(report_path, report)
    except OSError as e:
        report["warnings"] = list(report.get("warnings") or []) + [
            f"post-commit report write failed: {e}"]
    return report


def check_migration(db_path: Path | str, *, root: Path | str | None = None,
                    allow_real_data: bool = False) -> dict[str, Any]:
    """Read-only migration status (no backup, no write, no sidecars).

    status: not_found | refused | already_migrated | needs_migration | failed
    """
    p = Path(db_path)
    base: dict[str, Any] = {"db_path": str(p), "root": str(root) if root is not None else None}
    if _is_real_library(p) and not allow_real_data:
        return {**base, "ok": False, "status": "refused",
                "code": "REAL_LIBRARY_REFUSED",
                "errors": ["refusing to check/migrate the real data/library5r.db "
                           "without allow_real_data=True (manual step only)"]}
    if not p.is_file():
        return {**base, "ok": False, "status": "not_found",
                "code": "DB_NOT_FOUND", "errors": [f"database not found: {p}"]}
    try:
        with _open_precheck(p) as conn:
            if _is_v2(conn):
                need_api = not _has_api_clients(conn)
                need_tasks = not _has_task_tables(conn)
                need_tools = not _has_tool_tables(conn)
                if need_api or need_tasks or need_tools:
                    out = {**base, "ok": True, "status": "needs_migration",
                           "schema_version": 2, "needs_migration": True}
                    if need_api:
                        out["needs_v2_api_clients_patch"] = True
                    if need_tasks:
                        out["needs_v2_tasks_patch"] = True
                    if need_tools:
                        out["needs_v2_ai_tools_patch"] = True
                    out["needs_v2_b2_patch"] = bool(need_tasks or need_tools)
                    return out
                return {**base, "ok": True, "status": "already_migrated",
                        "schema_version": 2, "needs_migration": False}
            sv = _schema_version(conn)
            if sv not in (0, 1):
                return {**base, "ok": False, "status": "failed",
                        "schema_version": sv,
                        "errors": [f"unsupported schema_version {sv}"]}
            ftype = _file_object_type(conn)
            if ftype == "view":
                return {**base, "ok": False, "status": "failed",
                        "schema_version": sv,
                        "errors": ["files is already a view but schema_version != 2"]}
            if ftype is None:
                if p.stat().st_size > 0:
                    return {**base, "ok": False, "status": "failed",
                            "schema_version": sv,
                            "errors": ["not a LiteratureHub library: legacy files "
                                       "table is missing (database was not modified)"]}
                return {**base, "ok": True, "status": "needs_migration",
                        "schema_version": 0, "needs_migration": True,
                        "empty_database": True}
            errs = _v1_schema_errors(conn)
            if errs:
                return {**base, "ok": False, "status": "failed",
                        "schema_version": sv, "errors": errs}
            return {**base, "ok": True, "status": "needs_migration",
                    "schema_version": sv, "needs_migration": True}
    except (sqlite3.DatabaseError, OSError) as e:
        return {**base, "ok": False, "status": "failed",
                "errors": [f"not a readable SQLite database: {e}"]}


def create_v1_database(db_path: Path | str) -> Path:
    """Create an empty legacy schema-v1 database (test/helper use only)."""
    p = Path(db_path)
    if not _initialize_v1_if_empty(p):
        raise ValueError(f"refusing to initialise non-empty database: {p}")
    return p
