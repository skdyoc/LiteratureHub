"""SQLite data layer: normalized tables + FTS5 full-text index.

Design rules (phase 01):
- SQLite is the single source of truth; metadata.json is export-only.
- The importer never moves/copies user files; `files.path` keeps the original
  location and `files.sha256` provides identity + duplicate detection.
- Every metadata field write records provenance (source + confidence); values
  with source 'manual' are never overwritten by lower-confidence sources.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import indexing, merge_snapshot, pathnorm
from .core.lock import (LeaseError, LeaseMismatch, WriteLease,
                        WriteLeaseRequired)

#: SQLite error message raised by the INSTEAD OF triggers on the legacy
#: ``files`` view (lithub/migrations/schema.py).  Writes must go through
#: AssetStore; Database maps this message to a structured domain exception.
LEGACY_FILES_VIEW_MSG = "files is a read-only legacy view"


class ReadOnlyViolation(RuntimeError):
    """A write was attempted on a read-only (mode=ro) Database connection."""

    code = "READ_ONLY_VIOLATION"
    status_code = 409


class DatabaseNotFoundError(FileNotFoundError):
    """Read-only open of a database file that does not exist (nothing created)."""

    code = "DB_NOT_FOUND"
    status_code = 404


class LegacyFilesReadOnlyError(sqlite3.DatabaseError):
    """Structured error for writes against the legacy ``files`` view.

    Subclasses sqlite3.DatabaseError so existing low-level callers/tests that
    catch sqlite3.DatabaseError keep working; API handlers can use ``code`` /
    ``status_code`` for the unified error envelope.
    """

    code = "LEGACY_FILES_READ_ONLY"
    status_code = 409

    def __init__(self, message: str = LEGACY_FILES_VIEW_MSG):
        super().__init__(message)


_WRITE_KEYWORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER",
    "VACUUM", "REINDEX", "ATTACH", "DETACH", "BEGIN", "COMMIT", "ROLLBACK",
    "SAVEPOINT", "RELEASE",
})


def _sql_verb(sql: str) -> str:
    text = (sql or "").lstrip()
    # strip leading comments
    while text.startswith(("--", "/*")):
        if text.startswith("--"):
            nl = text.find(chr(10))
            text = "" if nl < 0 else text[nl + 1:].lstrip()
        else:
            end = text.find("*/")
            text = "" if end < 0 else text[end + 2:].lstrip()
    m = re.match(r"([A-Za-z]+)", text)
    return (m.group(1).upper() if m else "")


def _looks_like_write(sql: str) -> bool:
    verb = _sql_verb(sql)
    if verb in _WRITE_KEYWORDS:
        return True
    # PRAGMA statements are allowed for connection setup (busy_timeout,
    # query_only=ON, ...); the connection is mode=ro + query_only so actual
    # writes through a PRAGMA (e.g. journal_mode) still fail at SQLite level.
    return False


def _guard_read_only(sql: str) -> None:
    if _looks_like_write(sql):
        raise ReadOnlyViolation(
            "read-only Database connection refused a write statement: "
            f"{_sql_verb(sql) or 'SQL'}")


def _translate_db_error(exc: BaseException) -> BaseException:
    msg = str(exc)
    if LEGACY_FILES_VIEW_MSG in msg:
        return LegacyFilesReadOnlyError(msg)
    return exc


class _ReadOnlyCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):  # type: ignore[override]
        _guard_read_only(sql)
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError as e:
            if "readonly" in str(e).lower() or "query_only" in str(e).lower():
                raise ReadOnlyViolation(str(e)) from e
            raise

    def executemany(self, sql, seq):  # type: ignore[override]
        _guard_read_only(sql)
        try:
            return super().executemany(sql, seq)
        except sqlite3.OperationalError as e:
            if "readonly" in str(e).lower() or "query_only" in str(e).lower():
                raise ReadOnlyViolation(str(e)) from e
            raise

    def executescript(self, sql):  # type: ignore[override]
        raise ReadOnlyViolation("executescript is not allowed on a read-only connection")


class _ReadOnlyConnection(sqlite3.Connection):
    def cursor(self, factory=None):  # type: ignore[override]
        return super().cursor(factory or _ReadOnlyCursor)

    def execute(self, sql, parameters=()):  # type: ignore[override]
        _guard_read_only(sql)
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError as e:
            if "readonly" in str(e).lower() or "query_only" in str(e).lower():
                raise ReadOnlyViolation(str(e)) from e
            raise

    def executemany(self, sql, seq):  # type: ignore[override]
        _guard_read_only(sql)
        try:
            return super().executemany(sql, seq)
        except sqlite3.OperationalError as e:
            if "readonly" in str(e).lower() or "query_only" in str(e).lower():
                raise ReadOnlyViolation(str(e)) from e
            raise

    def executescript(self, sql):  # type: ignore[override]
        raise ReadOnlyViolation("executescript is not allowed on a read-only connection")


class _WriteCursor(sqlite3.Cursor):
    def execute(self, sql, parameters=()):  # type: ignore[override]
        try:
            return super().execute(sql, parameters)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise

    def executemany(self, sql, seq):  # type: ignore[override]
        try:
            return super().executemany(sql, seq)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise

    def executescript(self, sql):  # type: ignore[override]
        try:
            return super().executescript(sql)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise


class _WriteConnection(sqlite3.Connection):
    def cursor(self, factory=None):  # type: ignore[override]
        return super().cursor(factory or _WriteCursor)

    def execute(self, sql, parameters=()):  # type: ignore[override]
        try:
            return super().execute(sql, parameters)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise

    def executemany(self, sql, seq):  # type: ignore[override]
        try:
            return super().executemany(sql, seq)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise

    def executescript(self, sql):  # type: ignore[override]
        try:
            return super().executescript(sql)
        except sqlite3.DatabaseError as e:
            ne = _translate_db_error(e)
            if ne is not e:
                raise ne from e
            raise


def _locked(fn):
    """Serialize one Database method on the shared connection (RLock, reentrant)."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


#: Target schema version (2.0 asset model).  New *unmigrated* databases are
#: still created with the v1 schema below; the explicit migration in
#: ``lithub.migrations`` upgrades them after taking a backup.  ``_open`` must
#: never run v2 DDL automatically.
SCHEMA_VERSION = 2
LEGACY_SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    import_root TEXT NOT NULL DEFAULT '', -- absolute path of the scanned root (or 'elsevier-api')
    folder TEXT NOT NULL,                 -- stable key: path of the paper folder relative to import_root
    title TEXT,
    year INTEGER,
    journal TEXT,
    volume TEXT,
    issue TEXT,
    pages TEXT,
    doi TEXT,
    doi_normalized TEXT,
    abstract TEXT,
    keywords TEXT NOT NULL DEFAULT '[]',  -- JSON array
    notes TEXT NOT NULL DEFAULT '',
    pdf_status TEXT NOT NULL DEFAULT 'missing',   -- missing|available
    md_status TEXT NOT NULL DEFAULT 'missing',    -- missing|available
    kind TEXT NOT NULL DEFAULT 'article',         -- article|thesis|conference|other
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (import_root, folder)
);

CREATE TABLE IF NOT EXISTS authors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_authors (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    author_id INTEGER NOT NULL REFERENCES authors(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    PRIMARY KEY (paper_id, author_id)
);

CREATE TABLE IF NOT EXISTS tags (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_tags (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
    PRIMARY KEY (paper_id, tag_id)
);

CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                   -- pdf|md|image|layout|source_name|other
    path TEXT NOT NULL,                   -- original absolute path (read-only reference)
    rel_path TEXT NOT NULL DEFAULT '',    -- path relative to the paper folder
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'indexed',
    created_at TEXT NOT NULL,
    UNIQUE (paper_id, kind, rel_path)
);
CREATE INDEX IF NOT EXISTS idx_files_sha ON files(sha256);

CREATE TABLE IF NOT EXISTS metadata_provenance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    field TEXT NOT NULL,
    value TEXT,
    source TEXT NOT NULL,                 -- filename|markdown|crossref|openalex|manual|...
    confidence REAL NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (paper_id, field)
);

CREATE TABLE IF NOT EXISTS import_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    root TEXT NOT NULL,
    scanned_at TEXT NOT NULL,
    papers_found INTEGER NOT NULL,
    files_indexed INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,                   -- download_pdf|convert_md|enrich|import
    paper_id INTEGER REFERENCES papers(id) ON DELETE SET NULL,
    status TEXT NOT NULL,                 -- queued|running|done|error|not_configured|
                                          -- skipped_by_user|interrupted
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- phase-9: "记住这篇文献" - ONE paper the human judged unobtainable.
-- Deliberately per PAPER, never per publisher: a big supplier serves both
-- accessible and paid articles (ScienceDirect was the case that made this
-- explicit, 2026-09-20), so a publisher-level memory would silently skip the
-- good ones too. The CDP batch consults this and leaves such papers alone.
CREATE TABLE IF NOT EXISTS paper_skips (
    paper_id INTEGER PRIMARY KEY REFERENCES papers(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                   -- needs_payment|needs_login|no_access|other
    reason TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'human', -- human|panel
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL,                -- crossref|openalex|elsevier|unpaywall|mineru
    paper_id INTEGER,
    purpose TEXT NOT NULL DEFAULT '',
    called_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER,                     -- NULL for knowledge-base asks
    kind TEXT NOT NULL,                   -- summarize|keypoints|tags|ask|kb_ask
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    status TEXT NOT NULL,                 -- done|error|not_configured
    detail TEXT NOT NULL DEFAULT '',
    input_chars INTEGER NOT NULL DEFAULT 0,
    output_chars INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_outputs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    paper_id INTEGER NOT NULL,
    kind TEXT NOT NULL,                   -- summarize|keypoints (latest wins per pair)
    content TEXT NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- phase-4: merge audit log enabling undo (nothing on disk ever changes)
CREATE TABLE IF NOT EXISTS merge_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keep_id INTEGER NOT NULL,
    drop_id INTEGER NOT NULL,
    kept_folder TEXT NOT NULL,
    dropped_folder TEXT NOT NULL,
    snapshot TEXT NOT NULL,               -- full JSON snapshot of everything moved
    undone INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- phase-5: NE-style groups. manual = explicit membership; smart = dynamic
-- criteria evaluated at query time ({"by": "year|journal|tag|has_pdf|
-- has_md", "value": ...}); deleting a group only unbinds papers.
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    kind TEXT NOT NULL DEFAULT 'manual',  -- manual|smart
    criteria TEXT NOT NULL DEFAULT '{}',  -- JSON, smart groups only
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_groups (
    paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    PRIMARY KEY (paper_id, group_id)
);

-- 2.0-b1: API clients (bearer tokens stored as SHA-256 hashes only).
-- credential_type is assigned server-side; never read from request bodies.
CREATE TABLE IF NOT EXISTS api_clients (
    client_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scopes TEXT NOT NULL DEFAULT '[]',
    credential_type TEXT NOT NULL DEFAULT 'external_client'
        CHECK(credential_type IN ('desktop_owner','cli_owner','external_client')),
    created_at TEXT NOT NULL,
    last_used_at TEXT,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_clients_token_hash ON api_clients(token_hash);

CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
    papers_id UNINDEXED,
    title, journal, abstract, authors_text, keywords, notes, md_body,
    tokenize='unicode61'
);

-- phase-3: trigram table for SUBSTRING search (incl. Chinese 子串).
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts3 USING fts5(
    papers_id UNINDEXED,
    body,
    tokenize='trigram'
);
"""

_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts USING fts5(
    papers_id UNINDEXED,
    title, journal, abstract, authors_text, keywords, notes, md_body,
    tokenize='unicode61'
);

-- phase-3: trigram table for SUBSTRING search (incl. Chinese 子串).
-- word-based papers_fts stays untouched so English word search does not
-- regress; the trigram body concatenates all searchable text.
CREATE VIRTUAL TABLE IF NOT EXISTS papers_fts3 USING fts5(
    papers_id UNINDEXED,
    body,
    tokenize='trigram'
);
"""

# Fields whose provenance-protected value may be updated by lower sources.
PROVENANCE_FIELDS = {
    "title", "year", "journal", "volume", "issue", "pages", "doi",
    "abstract", "keywords", "authors", "notes", "kind",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sqlite_selftest() -> str:
    """Check SQLite FTS5 + trigram support on an in-memory db; returns version.

    Lives here (the sqlite3 whitelist) so doctor/selftest never call
    sqlite3.connect from a business module.
    """
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x, tokenize='trigram')")
        return sqlite3.sqlite_version
    finally:
        con.close()


def _is_network_path(p: Path | str) -> bool:
    """True when the path lives on a UNC/network-mapped drive (no WAL there)."""
    s = str(p)
    if s.startswith("\\\\"):
        return True
    try:
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(
            str(Path(s).resolve().anchor)) == 4  # DRIVE_REMOTE
    except Exception:
        return False


def normalize_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    d = doi.strip().lower()
    d = re.sub(r"^https?://(dx\.)?doi\.org/", "", d)
    d = re.sub(r"^doi:\s*", "", d)
    return d or None


def _initialize_fresh_v2(conn: sqlite3.Connection) -> None:
    """Use the migration's exact support columns, views and triggers atomically."""
    from .migrations import schema
    from .migrations.v1_to_v2 import _ensure_v2_legacy_tables

    conn.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA)
    _ensure_v2_legacy_tables(conn)
    for stmt in schema.SHADOW_STATEMENTS:
        conn.execute(stmt)
    conn.execute(schema.FILES_LEGACY_SQL)
    conn.execute("DROP TABLE files")
    for stmt in schema.SWITCH_STATEMENTS:
        conn.execute(stmt)
    conn.executemany("INSERT INTO meta(key, value) VALUES(?, ?)",
                     [(k, str(SCHEMA_VERSION)) for k in
                      ("schema_version", "assets_schema_version")])
    conn.commit()

class Database:
    """SQLite data access, opened explicitly read-only or write-with-lease.

    * ``Database.open_read(path)``  -> ``mode=ro`` URI + ``PRAGMA query_only``
      (never creates data dirs, config or sidecar files; WAL sidecars are
      copied to a private temp dir first so SQLite recovery never touches the
      live files).
    * ``Database.open_write(path, lease=...)`` -> requires a held
      :class:`~lithub.core.lock.WriteLease` covering this root/database; the
      lease is re-checked on every connection access and transaction.

    There is deliberately no unlocked default constructor: ``Database(path)``
    without a lease raises :class:`WriteLeaseRequired`.
    """

    def __init__(self, path: Path | str, *, mode: str = "write",
                 lease: WriteLease | None = None, root: Path | str | None = None):
        if mode not in ("read", "write"):
            raise ValueError(f"unknown database mode: {mode!r}")
        self.path = Path(path)
        self._mode = mode
        self.read_only = (mode == "read")
        self._lease = lease
        self._root = Path(root) if root is not None else None
        self._read_tmpdir: Path | None = None
        self._lock = threading.RLock()
        self.smart_cfg = None
        self.smart_lock = threading.Lock()
        self.smart_quality = None
        self.smart_probes = {}
        self._tx_depth = 0
        self._conn_obj: sqlite3.Connection | None = None
        self._is_v2_flag: bool | None = None
        if not self.read_only:
            self._check_lease(initial=True)
        elif not self.path.is_file():
            raise DatabaseNotFoundError(f"database not found: {self.path}")

    @classmethod
    def open_read(cls, path: Path | str, *, root: Path | str | None = None) -> "Database":
        return cls(path, mode="read", root=root)

    @classmethod
    def open_write(cls, path: Path | str, *, lease: WriteLease,
                   root: Path | str | None = None) -> "Database":
        return cls(path, mode="write", lease=lease, root=root)

    def _check_lease(self, initial: bool = False) -> None:
        if self.read_only:
            return
        lease = self._lease
        if lease is None or not isinstance(lease, WriteLease):
            raise WriteLeaseRequired(
                f"write access to {self.path} requires a held WriteLease "
                "(use Database.open_write(path, lease=...) or bootstrap())")
        lease.assert_held()

        def _norm(p: Path | str) -> str:
            try:
                return os.path.normcase(str(Path(p).resolve()))
            except OSError:
                return os.path.normcase(str(Path(p).absolute()))
        if _norm(self.path) != _norm(lease.db_path):
            raise LeaseMismatch(
                f"write lease covers {lease.db_path}, not {self.path}")
        if self._root is not None:
            if _norm(self._root) != _norm(lease.root):
                raise LeaseMismatch(
                    f"write lease belongs to root {lease.root}, not {self._root}")

    @property
    def lease(self) -> WriteLease | None:
        return self._lease

    @property
    def _conn(self):
        with self._lock:
            if self.read_only:
                if self._conn_obj is None:
                    self._open_read()
                return self._conn_obj
            self._check_lease()
            if self._conn_obj is None:
                self._open()
            return self._conn_obj

    @property
    def is_v2(self) -> bool:
        """True only when this connection points at a migrated schema-v2 db."""
        with self._lock:
            _ = self._conn
            return bool(self._is_v2_flag)

    def _schema_is_v2(self, conn: sqlite3.Connection) -> bool:
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not row or str(row[0]) != str(SCHEMA_VERSION):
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

    def _open_read(self) -> None:
        """Open strictly read-only without creating or modifying any file.

        A sidecar-free file is opened with ``mode=ro&immutable=1`` (verified:
        no -wal/-shm appears).  When -wal/-shm/-journal exist (a live writer
        or an unclean shutdown) the complete file set is copied into a private
        temp dir and SQLite recovery runs only on that copy.
        """
        if self._conn_obj is not None:
            return
        if not self.path.is_file():
            raise DatabaseNotFoundError(f"database not found: {self.path}")
        raw = str(self.path)
        sidecars = [Path(raw + suffix) for suffix in ("-wal", "-shm", "-journal")]
        tmpdir: Path | None = None
        try:
            if any(p.exists() for p in sidecars):
                tmpdir = Path(tempfile.mkdtemp(prefix="lithub-read-"))
                name = Path(raw).name
                for suffix in ("", "-wal", "-shm", "-journal"):
                    src = Path(raw + suffix)
                    if src.exists():
                        shutil.copy2(str(src), str(tmpdir / (name + suffix)))
                open_path = tmpdir / name
                uri = open_path.resolve().as_uri() + "?mode=ro"
            else:
                open_path = Path(raw).resolve()
                uri = open_path.as_uri() + "?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=30,
                                   check_same_thread=False,
                                   factory=_ReadOnlyConnection)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._conn_obj = conn
            self._read_tmpdir = tmpdir
            self._is_v2_flag = self._schema_is_v2(conn)
        except BaseException:
            if self._conn_obj is not None:
                try:
                    self._conn_obj.close()
                except Exception:
                    pass
                self._conn_obj = None
            if tmpdir is not None:
                shutil.rmtree(tmpdir, ignore_errors=True)
            self._read_tmpdir = None
            raise

    def _open(self) -> None:
        if self._conn_obj is not None:
            return
        self._check_lease()
        is_new = not self.path.exists() or self.path.stat().st_size == 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # timeout=30: wait out concurrent writers (a busy smb moment or a
        # maintenance script) instead of blowing up the caller after 5s
        conn = sqlite3.connect(str(self.path), check_same_thread=False,
                               timeout=30, factory=_WriteConnection)
        self._conn_obj = conn
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            if not is_new and not self._schema_is_v2(conn):
                from .migrations.v1_to_v2 import _v1_schema_errors, _schema_version
                if _schema_version(conn) != LEGACY_SCHEMA_VERSION or _v1_schema_errors(conn):
                    raise ValueError("数据库格式未知或缺少必要表，已拒绝写入")
            # WAL needs shared-memory (-shm) locking, which SMB/network shares do
            # not honor: writes then hang or corrupt ("database disk image is
            # malformed", seen live on \\host\share). WAL only on local drives;
            # network drives stay on the default rollback journal.
            if not _is_network_path(self.path):
                conn.execute("PRAGMA journal_mode=WAL")
            if self._schema_is_v2(conn):
                # Schema 2 (upgraded explicitly with backup by
                # lithub.migrations): do not run legacy DDL/ALTER/FTS repair
                # on every open.  All v2 objects are already present.
                self._is_v2_flag = True
                conn.commit()
                return
            # Existing v1 databases remain legacy until an explicit,
            # backup-first migration.  An empty path is a new install and gets
            # the current schema in one transaction so first use is complete.
            self._is_v2_flag = False
            if is_new:
                _initialize_fresh_v2(conn)
                self._is_v2_flag = True
                return
            conn.executescript(_SCHEMA)
            conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(LEGACY_SCHEMA_VERSION),),
            )
            # migration: older papers_fts lacked the journal column (thesis-type
            # values like "硕士学位论文" must be searchable). FTS5 cannot ALTER,
            # so drop+recreate+reindex; md-body terms return on the next re-import.
            try:
                conn.execute("SELECT journal FROM papers_fts LIMIT 1").fetchone()
                fts_ok = True
            except sqlite3.OperationalError:
                fts_ok = False
            if not fts_ok:
                with self.tx() as c:
                    c.execute("DROP TABLE IF EXISTS papers_fts")
                    c.executescript(_FTS_SCHEMA)
                    ids = [r[0] for r in c.execute("SELECT id FROM papers")]
                for pid in ids:
                    self.reindex_fts(pid)
            # phase-3: backfill the trigram table for pre-existing databases
            # (metadata-only here; md bodies return on the next re-import).
            n_papers = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
            n_fts3 = conn.execute("SELECT COUNT(*) FROM papers_fts3").fetchone()[0]
            if n_papers and not n_fts3:
                for pid in [r[0] for r in conn.execute(
                        "SELECT id FROM papers")]:
                    self.reindex_fts(pid)
            # phase-5: lossless migration - files.managed flag for the
            # managed-copy library (0 = original path only, 1 = copy exists
            # under data/library/{folder}/)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(files)")}
            if "managed" not in cols:
                conn.execute(
                    "ALTER TABLE files ADD COLUMN managed INTEGER NOT NULL DEFAULT 0")
            if "managed_name" not in cols:
                conn.execute("ALTER TABLE files ADD COLUMN managed_name TEXT")
            # phase-6: papers.kind (article default; values validated on write)
            pcols = {r[1] for r in conn.execute("PRAGMA table_info(papers)")}
            if "kind" not in pcols:
                conn.execute(
                    "ALTER TABLE papers ADD COLUMN kind TEXT NOT NULL "
                    "DEFAULT 'article'")
            conn.commit()
        except BaseException:
            self._conn_obj = None
            try:
                conn.close()
            except Exception:
                pass
            raise

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self.read_only:
                raise ReadOnlyViolation(
                    "read-only Database connection cannot start a write transaction")
            self._check_lease()
            # Nested helpers must never commit the caller's merge/undo.
            nested = self._tx_depth > 0
            if nested:
                self._conn.execute("SAVEPOINT nested_write")
            self._tx_depth += 1
            try:
                yield self._conn
                if nested:
                    self._conn.execute("RELEASE nested_write")
                else:
                    self._conn.commit()
            except BaseException:
                if nested and self._conn.in_transaction:
                    self._conn.execute("ROLLBACK TO nested_write")
                    self._conn.execute("RELEASE nested_write")
                else:
                    self._conn.rollback()
                raise
            finally:
                self._tx_depth -= 1

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Single write transaction that takes the write lock up front.

        Used by merge/undo, body rebuilds and asset validation so pre-checks
        and all writes see the same snapshot.  A nested call (only possible
        from an outer transaction on the same object) degrades to a SAVEPOINT
        so an outer caller still owns commit/rollback.
        """
        with self._lock:
            if self.read_only:
                raise ReadOnlyViolation(
                    "read-only Database connection cannot start a write transaction")
            self._check_lease()
            if self._tx_depth > 0:
                self._conn.execute("SAVEPOINT immediate_write")
                self._tx_depth += 1
                try:
                    yield self._conn
                    self._conn.execute("RELEASE immediate_write")
                except BaseException:
                    try:
                        if self._conn.in_transaction:
                            self._conn.execute("ROLLBACK TO immediate_write")
                            self._conn.execute("RELEASE immediate_write")
                    except sqlite3.DatabaseError:
                        pass
                    raise
                finally:
                    self._tx_depth -= 1
                return
            conn = self._conn
            if conn.in_transaction:
                conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield conn
                if conn.in_transaction:
                    conn.commit()
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.DatabaseError:
                    pass
                raise
            finally:
                self._tx_depth -= 1
                # Never leak an open transaction to the next caller.
                try:
                    if conn.in_transaction:
                        conn.rollback()
                except sqlite3.DatabaseError:
                    pass

    def _inferred_root(self) -> Path:
        return indexing.infer_db_root(self.path)

    def _asset_store_for(self, cfg=None, root=None):
        from .asset_store import AssetStore
        return AssetStore(cfg, self, root=root if root is not None
                          else self._inferred_root())

    @_locked
    def close(self) -> None:
        if self._conn_obj is not None:
            try:
                self._conn_obj.close()
            finally:
                self._conn_obj = None
        if self._read_tmpdir is not None:
            shutil.rmtree(self._read_tmpdir, ignore_errors=True)
            self._read_tmpdir = None
        self._is_v2_flag = None
        self._tx_depth = 0

    # ---------------- papers ----------------

    def upsert_paper(self, folder: str, import_root: str = "") -> tuple[int, bool]:
        """Create paper row if absent. Returns (id, created).

        Unique key is (import_root, folder): the same folder name under two
        different roots is TWO different papers and must not overwrite.
        """
        with self.tx() as c:
            row = c.execute(
                "SELECT id FROM papers WHERE import_root=? AND folder=?",
                (import_root, folder)).fetchone()
            if row:
                if self.is_v2:
                    indexing.ensure_paper_index_row(c, int(row["id"]))
                return int(row["id"]), False
            ts = now()
            cur = c.execute(
                "INSERT INTO papers(import_root, folder, created_at, updated_at) "
                "VALUES(?,?,?,?)",
                (import_root, folder, ts, ts),
            )
            pid = int(cur.lastrowid)
            if self.is_v2:
                indexing.ensure_paper_index_row(c, pid, ts=ts)
            return pid, True

    def _clear_field(self, c: sqlite3.Connection, paper_id: int, field: str) -> None:
        if field == "authors":
            c.execute("DELETE FROM paper_authors WHERE paper_id=?", (paper_id,))
        elif field == "keywords":
            c.execute("UPDATE papers SET keywords='[]' WHERE id=?", (paper_id,))
        elif field == "doi":
            c.execute("UPDATE papers SET doi=NULL, doi_normalized=NULL WHERE id=?",
                      (paper_id,))
        elif field == "notes":
            c.execute("UPDATE papers SET notes='' WHERE id=?", (paper_id,))
        else:
            c.execute(f"UPDATE papers SET {field}=NULL WHERE id=?", (paper_id,))
        c.execute(
            "INSERT INTO metadata_provenance(paper_id, field, value, source, confidence, updated_at) "
            "VALUES(?,?,NULL,'manual',1.0,?) "
            "ON CONFLICT(paper_id, field) DO UPDATE SET value=NULL, source='manual', "
            "confidence=1.0, updated_at=excluded.updated_at",
            (paper_id, field, now()))
        if field in indexing.FTS_METADATA_FIELDS and self.is_v2:
            indexing.mark_metadata_stale_in_tx(c, paper_id)

    def _set_field_in_tx(self, c: sqlite3.Connection, paper_id: int,
                         field: str, value: Any, source: str,
                         confidence: float) -> bool:
        """Same provenance rules as :meth:`set_field`, on a caller-owned
        connection/transaction (merge/undo use this; it never commits)."""
        if field not in PROVENANCE_FIELDS:
            raise ValueError(f"field {field!r} is not provenance-managed")
        if value in (None, "", []):
            if source != "manual":
                return False  # automatic sources never clear data
            self._clear_field(c, paper_id, field)
            c.execute("UPDATE papers SET updated_at=? WHERE id=?",
                      (now(), paper_id))
            return True
        stored = (json.dumps(value, ensure_ascii=False)
                  if isinstance(value, list) else str(value))
        cur_row = c.execute(
            "SELECT value, source, confidence FROM metadata_provenance "
            "WHERE paper_id=? AND field=?", (paper_id, field)).fetchone()
        if cur_row:
            if cur_row["source"] == "manual" and source != "manual":
                return False
            if (float(cur_row["confidence"]) > confidence
                    and cur_row["value"] != stored):
                if not (field == "authors"
                        and self._author_list_extends(cur_row["value"],
                                                      value)):
                    return False
        c.execute(
            "INSERT INTO metadata_provenance(paper_id, field, value, source, "
            "confidence, updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(paper_id, field) DO UPDATE SET "
            "value=excluded.value, source=excluded.source, "
            "confidence=excluded.confidence, updated_at=excluded.updated_at "
            "WHERE NOT (metadata_provenance.source='manual' AND "
            "excluded.source!='manual')",
            (paper_id, field, stored, source, confidence, now()))
        col = "doi_normalized" if field == "doi" else field
        if field == "authors":
            self._set_authors(c, paper_id, value)
        elif field == "keywords":
            c.execute("UPDATE papers SET keywords=? WHERE id=?",
                      (stored, paper_id))
        elif field == "doi":
            c.execute("UPDATE papers SET doi=?, doi_normalized=? WHERE id=?",
                      (stored, normalize_doi(stored), paper_id))
        else:
            c.execute(f"UPDATE papers SET {col}=? WHERE id=?",
                      (stored, paper_id))
        c.execute("UPDATE papers SET updated_at=? WHERE id=?",
                  (now(), paper_id))
        if field in indexing.FTS_METADATA_FIELDS and self.is_v2:
            indexing.mark_metadata_stale_in_tx(c, paper_id)
        return True

    def set_field(self, paper_id: int, field: str, value: Any,
                  source: str, confidence: float) -> bool:
        """Write a metadata field with provenance.

        Refuses to overwrite a value from a strictly more trustworthy source
        (manual=1.0 is never replaced; equal sources update in place).
        An EMPTY value from source 'manual' is an explicit clear request:
        the column is nulled and the provenance records the manual clear.
        In schema v2 FTS-relevant fields mark metadata_status='stale' in the
        same transaction (body/body_status untouched).
        Returns True when the stored value changed.
        """
        if field not in PROVENANCE_FIELDS:
            raise ValueError(f"field {field!r} is not provenance-managed")
        with self.tx() as c:
            return self._set_field_in_tx(c, paper_id, field, value, source,
                                         confidence)

    def _set_authors(self, c: sqlite3.Connection, paper_id: int,
                     names: list[str] | str) -> None:
        # Callers sometimes pass a plain string (AI JSON output, the edit
        # form, filename parsing). Iterating a str yields CHARACTERS - the
        # one-char author rows that polluted the library came from exactly
        # this. ";" is the project-wide author separator (review form, AI
        # prompt); a string without it is ONE author.
        if isinstance(names, str):
            parts = [p.strip() for p in names.split(";") if p.strip()]
            names = parts if parts else [names.strip()]
        c.execute("DELETE FROM paper_authors WHERE paper_id=?", (paper_id,))
        for pos, name in enumerate(names):
            name = str(name).strip()
            if not name:
                continue
            c.execute("INSERT OR IGNORE INTO authors(name) VALUES(?)", (name,))
            aid = c.execute("SELECT id FROM authors WHERE name=?", (name,)).fetchone()["id"]
            c.execute(
                "INSERT OR IGNORE INTO paper_authors(paper_id, author_id, position) VALUES(?,?,?)",
                (paper_id, aid, pos),
            )

    @staticmethod
    def _author_list_extends(stored_value, new_value) -> bool:
        """True when `new_value` keeps every stored author and only adds some.

        The guard uses it for field='authors' so a fuller list from a
        lower-confidence source may complete a truncated one - while a
        CONFLICTING list (a name removed or changed) is still refused.
        """
        if not isinstance(new_value, list) or not new_value:
            return False
        try:
            old = json.loads(stored_value or "[]")
        except Exception:
            return False
        if not isinstance(old, list) or not old:
            return False
        return set(map(str, old)) < set(map(str, new_value))

    def set_status(self, paper_id: int, pdf_status: str | None = None,
                   md_status: str | None = None) -> None:
        with self.tx() as c:
            if pdf_status:
                c.execute("UPDATE papers SET pdf_status=? WHERE id=?", (pdf_status, paper_id))
            if md_status:
                c.execute("UPDATE papers SET md_status=? WHERE id=?", (md_status, paper_id))
            c.execute("UPDATE papers SET updated_at=? WHERE id=?", (now(), paper_id))

    # ---------------- files ----------------

    def upsert_file(self, paper_id: int, kind: str, path: Path, rel_path: str,
                    sha256: str, size: int, mtime: str) -> bool:
        """Index one file. Returns True when a new row was created.

        Schema v2 routes this legacy helper through the AssetStore: content
        changes create a new immutable asset/link instead of overwriting the
        old row, while preserving the legacy boolean return value.
        """
        if self.is_v2:
            from .asset_store import AssetStore, AssetStoreError, state_aware_call
            pid = int(paper_id)
            with self._lock:
                had = bool(self._conn.execute(
                    "SELECT 1 FROM files WHERE paper_id=? AND kind=? AND rel_path=?",
                    (pid, kind, rel_path)).fetchone())
            try:
                store = AssetStore(None, self, root=None)
                key = ("db-upsert:" + str(pid) + ":" + str(kind) + ":" +
                       str(rel_path) + ":" + str(sha256) + ":" + str(path))
                res = state_aware_call(
                    self, pid, kind, key,
                    lambda ik: store.compat_upsert_file(
                        paper_id=pid, kind=kind, path=path, rel_path=rel_path,
                        sha256=sha256, size=size, mtime=mtime,
                        idempotency_key=ik))
            except AssetStoreError:
                raise
            return bool(res.get("created") and not had)
        with self.tx() as c:
            row = c.execute(
                "SELECT id, sha256, size, mtime FROM files WHERE paper_id=? AND kind=? AND rel_path=?",
                (paper_id, kind, rel_path),
            ).fetchone()
            ts = now()
            if row:
                c.execute(
                    "UPDATE files SET managed_name=CASE WHEN sha256=? THEN managed_name END, "
                    "path=?, sha256=?, size=?, mtime=?, status='indexed' WHERE id=?",
                    (sha256, str(path), sha256, size, mtime, row["id"]),
                )
                return False
            c.execute(
                "INSERT INTO files(paper_id, kind, path, rel_path, sha256, size, mtime, status, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (paper_id, kind, str(path), rel_path, sha256, size, mtime, "indexed", ts),
            )
            return True

    @_locked
    def get_file(self, paper_id: int, kind: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM files WHERE paper_id=? AND kind=? ORDER BY id LIMIT 1",
            (paper_id, kind),
        ).fetchone()

    # ---------------- FTS ----------------

    @_locked
    def indexed_body(self, paper_id: int) -> str:
        row = self._conn.execute("SELECT md_body FROM papers_fts WHERE papers_id=?",
                                 (paper_id,)).fetchone()
        return (row[0] or "") if row else ""

    def _reindex_fts_legacy(self, c: sqlite3.Connection, paper_id: int,
                            md_body: str | None) -> None:
        if md_body is None:
            row = c.execute(
                "SELECT md_body FROM papers_fts WHERE papers_id=? ORDER BY rowid LIMIT 1",
                (paper_id,)).fetchone()
            md_body = (row[0] or "") if row else ""
        c.execute("DELETE FROM papers_fts WHERE papers_id=?", (paper_id,))
        c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (paper_id,))
        p = c.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
        if not p:
            return
        authors = " ".join(
            r["name"] for r in c.execute(
                "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
                "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))
        )
        c.execute(
            "INSERT INTO papers_fts(papers_id, title, journal, abstract, "
            "authors_text, keywords, notes, md_body) VALUES(?,?,?,?,?,?,?,?)",
            (paper_id, p["title"] or "", p["journal"] or "",
             p["abstract"] or "", authors,
             p["keywords"] or "", p["notes"] or "", md_body or ""),
        )
        body = " ".join(filter(None, [
            p["title"] or "", p["journal"] or "", p["abstract"] or "",
            authors, p["keywords"] or "", p["notes"] or "", md_body or ""]))
        c.execute("INSERT INTO papers_fts3(papers_id, body) VALUES(?,?)",
                  (paper_id, body))

    def reindex_metadata(self, paper_id: int) -> dict[str, Any]:
        """Metadata-only FTS refresh: preserves the body and body_status.

        On failure the old FTS rows are kept (transaction rollback) and
        metadata_status becomes 'error' in a separate transaction.
        """
        if not self.is_v2:
            with self.tx() as c:
                self._reindex_fts_legacy(c, paper_id, None)
            return {"changed": True, "legacy": True}
        try:
            with self._immediate_tx() as c:
                return indexing.reindex_metadata_in_tx(c, paper_id)
        except Exception as e:
            msg = f"metadata reindex failed: {type(e).__name__}: {e}"[:900]
            try:
                with self._immediate_tx() as c:
                    indexing.set_metadata_status_in_tx(c, paper_id, "error", msg)
            except Exception:
                pass
            raise

    def reindex_fts(self, paper_id: int, md_body: str | None = None) -> None:
        """Compatibility entry point.

        ``md_body is None`` -> metadata-only refresh (body preserved,
        body_status untouched).  An explicit body string is the legacy
        low-level override used by tests/v1 paths; schema-v2 content paths
        rebuild bodies from active indexed Markdown assets instead.
        """
        if not self.is_v2:
            with self.tx() as c:
                self._reindex_fts_legacy(c, paper_id, md_body)
            return
        if md_body is None:
            self.reindex_metadata(paper_id)
            return
        body = md_body or ""
        try:
            with self._immediate_tx() as c:
                meta = indexing.metadata_fields(c, paper_id)
                if meta is None:
                    c.execute("DELETE FROM papers_fts WHERE papers_id=?",
                              (paper_id,))
                    c.execute("DELETE FROM papers_fts3 WHERE papers_id=?",
                              (paper_id,))
                    if indexing._has_table(c, "paper_index_status"):
                        c.execute("DELETE FROM paper_index_status "
                                  "WHERE paper_id=?", (paper_id,))
                    return
                indexing._write_fts_rows_in_tx(c, paper_id, meta, body)
                indexing.set_metadata_status_in_tx(c, paper_id, "indexed")
                body_sha = indexing._sha256_text(body)
                source_key = indexing._sha256_text(
                    indexing.canonical_json({"v": 1, "direct": True,
                                             "sha256": body_sha}))
                indexing._set_body_fields_in_tx(
                    c, paper_id,
                    status="indexed" if body else "missing", error="",
                    source_key=source_key, body_sha256=body_sha,
                    body_chars=len(body), stamp_indexed=True)
        except Exception as e:
            msg = f"body reindex failed: {type(e).__name__}: {e}"[:900]
            try:
                with self._immediate_tx() as c:
                    indexing._set_body_fields_in_tx(
                        c, paper_id, status="error", error=msg)
            except Exception:
                pass
            raise

    def rebuild_paper_body(self, paper_id: int, *, cfg=None,
                           root=None) -> dict[str, Any]:
        """Rebuild one paper's body from its active indexed Markdown assets."""
        if not self.is_v2:
            with self.tx() as c:
                self._reindex_fts_legacy(c, paper_id, None)
            return {"legacy": True, "changed": True}
        store = self._asset_store_for(cfg=cfg, root=root)
        with self._immediate_tx() as c:
            res = indexing.rebuild_body_in_tx(store, c, paper_id)
        for aid in res.get("triggers") or []:
            try:
                self.validate_asset(aid, cfg=cfg, root=root, fanout=True)
            except Exception:
                pass
        return res

    def validate_asset(self, asset_id: str, *, cfg=None, root=None,
                       fanout: bool = True) -> dict[str, Any]:
        """Asset indexing/validation flow (the only writer of
        asset_index_state outside the explicit migration)."""
        if not self.is_v2:
            return {"ok": False, "asset_id": asset_id, "changed": False,
                    "error": "database is not schema v2"}
        with self._immediate_tx() as c:
            res = indexing.validate_asset_in_tx(self, c, asset_id, cfg=cfg,
                                                root=root)
        if (res.get("changed") and res.get("kind") == "md" and fanout):
            self.rebuild_papers_for_asset(asset_id, cfg=cfg, root=root)
        return res

    def rebuild_papers_for_asset(self, asset_id: str, *, cfg=None,
                                 root=None) -> dict[str, Any]:
        """Fan out an asset state change to every linked searchable paper.

        All affected papers are marked stale first, then each paper is
        rebuilt in its own transaction; one paper failing never prevents the
        others from being rebuilt.
        """
        if not self.is_v2:
            return {"ok": False, "papers": [], "errors": [],
                    "error": "database is not schema v2"}
        asset = self._conn.execute(
            "SELECT kind FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
        if not asset or asset["kind"] != "md":
            return {"ok": True, "papers": [], "errors": []}
        with self._lock:
            pids = [int(r["paper_id"]) for r in self._conn.execute(
                "SELECT DISTINCT pa.paper_id FROM paper_assets pa JOIN assets a "
                "ON a.asset_id=pa.asset_id WHERE pa.asset_id=? AND pa.search_enabled=1 "
                "AND pa.status<>'superseded' AND a.kind='md' ORDER BY pa.paper_id",
                (asset_id,))]
        if not pids:
            return {"ok": True, "papers": [], "errors": []}
        with self._immediate_tx() as c:
            for pid in pids:
                indexing.mark_body_stale_in_tx(c, pid)
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        for pid in pids:
            try:
                r = self.rebuild_paper_body(pid, cfg=cfg, root=root)
                results.append({"paper_id": pid, "status": r.get("status"),
                                "changed": bool(r.get("changed"))})
            except Exception as e:
                msg = f"body rebuild failed: {type(e).__name__}: {e}"[:900]
                errors.append({"paper_id": pid, "error": msg})
                try:
                    with self._immediate_tx() as c:
                        indexing._set_body_fields_in_tx(
                            c, pid, status="error", error=msg)
                except Exception:
                    pass
        return {"ok": not errors, "papers": results, "errors": errors}

    def _short_fragments(self, q: str) -> dict[int, str]:
        """Scan only the indexed text, once. FTS5 cannot match a partial trigram."""
        hits = {}
        # Stream one document at a time. Literal matching keeps % and _ literal.
        pattern = re.compile(re.escape(q), re.IGNORECASE) if q.upper() != q.lower() else None
        for pid, body in self._conn.execute("SELECT papers_id, body FROM papers_fts3"):
            if not body:
                continue
            if pattern is None:
                pos = body.find(q)
            else:
                match = pattern.search(body)
                pos = match.start() if match else -1
            if pos >= 0:
                start, end = max(0, pos - 30), pos + len(q) + 60
                text = " ".join(body[start:end].split())
                hits[int(pid)] = ("…" if start else "") + text + ("…" if end < len(body) else "")
        return hits

    @_locked
    def search_substring(self, query: str) -> list[int]:
        """Literal substring search, including one- and two-character terms."""
        q = (query or "").strip()
        if not q:
            return []
        if len(q) < 3:
            return list(self._short_fragments(q))
        # FTS5 string literal: wrap in double quotes, escape inner quotes
        lit = '"' + q.replace('"', '""') + '"'
        try:
            rows = self._conn.execute(
                "SELECT papers_id FROM papers_fts3 WHERE papers_fts3 MATCH ? "
                "ORDER BY rank", (f"body:{lit}",)).fetchall()
        except sqlite3.OperationalError:
            return []
        return [int(r["papers_id"]) for r in rows]

    @_locked
    def search(self, query: str) -> list[int]:
        if not query.strip():
            return []
        q = " ".join(f'"{tok}"' for tok in
                     re.findall(r"[\w\u4e00-\u9fff]+", query))
        if not q:
            return []
        try:
            rows = self._conn.execute(
                "SELECT papers_id FROM papers_fts WHERE papers_fts MATCH ? ORDER BY rank",
                (q,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
        return [int(r["papers_id"]) for r in rows]

    # ---------------- queries ----------------

    @_locked
    def paper_row(self, paper_id: int) -> dict[str, Any] | None:
        row = self._conn.execute("SELECT * FROM papers WHERE id=?", (paper_id,)).fetchone()
        return dict(row) if row else None

    def list_papers(self, query: str = "", year: int | None = None,
                    has_pdf: bool | None = None, has_md: bool | None = None,
                    tag: str = "", sort: str = "updated_desc",
                    mode: str = "word", kind: str | None = None) -> list[dict[str, Any]]:
        # thread-safe: smart groups / api handlers run in a thread pool and
        # share this connection (check_same_thread=False); every access must
        # hold the lock or sqlite raises InterfaceError under concurrency.
        with self._lock:
            return self._list_papers_locked(
                query, year, has_pdf, has_md, tag, sort, mode, kind)

    def _list_papers_locked(self, query: str = "", year: int | None = None,
                    has_pdf: bool | None = None, has_md: bool | None = None,
                    tag: str = "", sort: str = "updated_desc",
                    mode: str = "word", kind: str | None = None) -> list[dict[str, Any]]:
        sql = ["SELECT p.* FROM papers p WHERE 1=1"]
        args: list[Any] = []
        if year:
            sql.append("AND p.year=?")
            args.append(year)
        if kind:
            sql.append("AND p.kind=?")
            args.append(kind)
        if has_pdf is True:
            sql.append("AND p.pdf_status='available'")
        elif has_pdf is False:
            sql.append("AND p.pdf_status!='available'")
        if has_md is True:
            sql.append("AND p.md_status='available'")
        elif has_md is False:
            sql.append("AND p.md_status!='available'")
        if tag:
            sql.append("AND p.id IN (SELECT pa.paper_id FROM paper_tags pa JOIN tags t "
                       "ON t.id=pa.tag_id WHERE t.name=?)")
            args.append(tag)
        term = query.strip()
        short = mode == "substring" and len(term) < 3
        fragments = {}
        if term:
            if short:
                fragments = self._short_fragments(term)
                ids = list(fragments)
            else:
                ids = self.search_substring(term) if mode == "substring" else self.search(term)
            # DOI is a separate metadata field, absent from both FTS tables.
            # Keep matches in the text alongside direct identifier matches.
            doi = normalize_doi(term)
            if doi and re.fullmatch(r"10\.\d{4,9}/\S+", doi):
                for pid, value in self._conn.execute(
                        "SELECT id, doi FROM papers WHERE doi_normalized=?", (doi,)):
                    fragments[pid] = f"DOI  {value}"
                ids = list(dict.fromkeys([*ids, *fragments]))
            if not ids:
                return []
            sql.append(f"AND p.id IN ({','.join('?' * len(ids))})")
            args.extend(ids)
        order = {"updated_desc": "p.updated_at DESC", "year_desc": "p.year DESC",
                 "year_asc": "p.year ASC", "title_asc": "p.title ASC"}.get(sort, "p.updated_at DESC")
        sql.append(f"ORDER BY {order}")
        rows = self._conn.execute(" ".join(sql), args).fetchall()
        by_id = {row["id"]: dict(row, authors=[], tags=[], snippet="") for row in rows}
        ids = list(by_id)
        for i in range(0, len(ids), 500):
            batch = ids[i:i+500]
            marks = ",".join("?" * len(batch))
            for field, table, relation, order in (
                    ("authors", "authors", "author", "pa.position"),
                    ("tags", "tags", "tag", "a.name")):
                for pid, name in self._conn.execute(
                        f"SELECT pa.paper_id, a.name FROM paper_{table} pa "
                        f"JOIN {table} a ON a.id=pa.{relation}_id "
                        f"WHERE pa.paper_id IN ({marks}) ORDER BY pa.paper_id, {order}", batch):
                    by_id[pid][field].append(name)
            if self.is_v2:
                for pid in batch:
                    by_id[pid].update(body_status="missing", body_chars=0,
                                      pdf_linked=False, md_linked=False)
                for pid, status, chars in self._conn.execute(
                        f"SELECT paper_id,body_status,body_chars FROM paper_index_status "
                        f"WHERE paper_id IN ({marks})", batch):
                    by_id[pid].update(body_status=status, body_chars=chars or 0)
                for pid, kind in self._conn.execute(
                        "SELECT p.paper_id,a.kind FROM paper_assets p JOIN assets a USING(asset_id) "
                        "WHERE p.status<>'superseded' AND a.kind IN ('pdf','md') "
                        f"AND p.paper_id IN ({marks})", batch):
                    by_id[pid][kind + "_linked"] = True
        for pid, fragment in fragments.items():
            if pid in by_id:
                by_id[pid]["snippet"] = fragment
        if term and not short and by_id:
            table = "papers_fts3" if mode == "substring" else "papers_fts"
            expr = ('body:"' + query.strip().replace('"', '""') + '"'
                    if mode == "substring" else
                    " ".join('"' + token + '"' for token in re.findall(r"\w+", query)))
            for pid, fragment in self._conn.execute(
                    f"SELECT papers_id, snippet({table}, -1, '', '', '…', 20) "
                    f"FROM {table} WHERE {table} MATCH ?", (expr,)):
                if int(pid) in by_id and int(pid) not in fragments:
                    by_id[int(pid)]["snippet"] = fragment or ""
        return list(by_id.values())

    @_locked
    def provenance(self, paper_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT field, value, source, confidence, updated_at FROM metadata_provenance "
            "WHERE paper_id=? ORDER BY field", (paper_id,))]

    def _add_tag_in_tx(self, c: sqlite3.Connection, paper_id: int, name: str,
                       source: str = "manual",
                       source_ref: str | None = None) -> bool:
        """Insert a tag link if absent (never changes an existing link's
        source).  Returns True when a new link row was created."""
        name = (name or "").strip()
        if not name:
            return False
        c.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (name,))
        tid = c.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()["id"]
        if self.is_v2:
            cur = c.execute(
                "INSERT OR IGNORE INTO paper_tags(paper_id, tag_id, source, "
                "source_ref) VALUES(?,?,?,?)",
                (int(paper_id), int(tid), source, source_ref))
        else:
            cur = c.execute(
                "INSERT OR IGNORE INTO paper_tags(paper_id, tag_id) VALUES(?,?)",
                (int(paper_id), int(tid)))
        return cur.rowcount > 0

    def add_tag(self, paper_id: int, name: str) -> None:
        name = name.strip()
        if not name:
            return
        with self.tx() as c:
            self._add_tag_in_tx(c, paper_id, name, "manual", None)

    def remove_tag(self, paper_id: int, name: str) -> None:
        """Remove only the paper↔tag link; the global tags row is kept."""
        with self.tx() as c:
            tid = c.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()
            if tid:
                c.execute("DELETE FROM paper_tags WHERE paper_id=? AND tag_id=?",
                          (paper_id, tid["id"]))

    @_locked
    def duplicate_report(self) -> dict[str, Any]:
        dup_files = [dict(r) for r in self._conn.execute(
            "SELECT sha256, COUNT(*) AS n, GROUP_CONCAT(DISTINCT folder) AS folders "
            "FROM files f JOIN papers p ON p.id=f.paper_id "
            "GROUP BY sha256 HAVING n>1")]
        dup_dois = [dict(r) for r in self._conn.execute(
            "SELECT doi_normalized, COUNT(*) AS n, GROUP_CONCAT(folder) AS folders "
            "FROM papers WHERE doi_normalized IS NOT NULL "
            "GROUP BY doi_normalized HAVING n>1")]
        return {"duplicate_files": dup_files, "duplicate_dois": dup_dois}

    @_locked
    def stats(self) -> dict[str, Any]:
        one = lambda q: self._conn.execute(q).fetchone()[0]  # noqa: E731
        years = [dict(r) for r in self._conn.execute(
            "SELECT year, COUNT(*) AS n FROM papers WHERE year IS NOT NULL "
            "GROUP BY year ORDER BY year DESC")]
        tags = [dict(r) for r in self._conn.execute(
            "SELECT t.name, COUNT(pt.paper_id) AS n FROM tags t "
            "LEFT JOIN paper_tags pt ON pt.tag_id=t.id "
            "GROUP BY t.name HAVING n>0 ORDER BY n DESC")]
        return {
            "papers": one("SELECT COUNT(*) FROM papers"),
            "with_pdf": one("SELECT COUNT(*) FROM papers WHERE pdf_status='available'"),
            "with_md": one("SELECT COUNT(*) FROM papers WHERE md_status='available'"),
            "files": one("SELECT COUNT(*) FROM files"),
            "years": years,
            "tags": tags,
        }

    def record_import(self, root: str, papers: int, files: int, note: str = "") -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO import_sources(root, scanned_at, papers_found, files_indexed, note) "
                "VALUES(?,?,?,?,?)", (root, now(), papers, files, note))

    def _create_job_in_tx(self, c: sqlite3.Connection, kind: str,
                          paper_id: int | None, status: str,
                          detail: str) -> int:
        ts = now()
        cur = c.execute(
            "INSERT INTO jobs(kind, paper_id, status, detail, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?)", (kind, paper_id, status, detail, ts, ts))
        return int(cur.lastrowid)

    def create_job(self, kind: str, paper_id: int | None, status: str, detail: str) -> int:
        with self.tx() as c:
            return self._create_job_in_tx(c, kind, paper_id, status, detail)

    # ---------------- phase-5: groups (NE-style) ------------------------------

    def create_group(self, name: str, kind: str = "manual",
                     criteria: dict | None = None) -> int:
        if kind not in ("manual", "smart", "search"):
            raise ValueError("kind must be manual|smart|search")
        if kind == "smart":
            from .services.smart_groups import validate
            validate(self, criteria)
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO groups(name, kind, criteria, created_at) "
                "VALUES(?,?,?,?)",
                (name.strip(), kind,
                 json.dumps(criteria or {}, ensure_ascii=False), now()))
            return int(cur.lastrowid)

    def rename_group(self, group_id: int, name: str) -> bool:
        with self.tx() as c:
            cur = c.execute("UPDATE groups SET name=? WHERE id=?",
                            (name.strip(), group_id))
            return cur.rowcount > 0

    def delete_group(self, group_id: int) -> bool:
        """Deleting a group only unbinds papers (cascade), never deletes them."""
        with self.tx() as c:
            cur = c.execute("DELETE FROM groups WHERE id=?", (group_id,))
            return cur.rowcount > 0

    @_locked
    def group_row(self, group_id: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM groups WHERE id=?",
                               (group_id,)).fetchone()
        return dict(r) if r else None

    def smart_matches(self, criteria: dict, *, strict=False) -> list[int]:
        from .services.smart_groups import Evaluation, validate
        try:
            if strict:
                validate(self, criteria)
            return Evaluation(self).matches(criteria)
        except ValueError:
            if strict:
                raise
            return []

    @_locked
    def list_groups(self) -> list[dict]:
        from .services.smart_groups import Evaluation
        evaluation = Evaluation(self, sidebar=True)
        out = []
        for r in self._conn.execute("SELECT * FROM groups ORDER BY kind, name"):
            g = dict(r)
            if g["kind"] == "smart":
                evaluation.using_quality = False
                try:
                    g["criteria"] = json.loads(g["criteria"] or "{}")
                    ids = evaluation.matches(g["criteria"])
                    g["count"] = len(ids) if ids is not None else None
                    if evaluation.using_quality:
                        g["inspection"] = True
                except ValueError:
                    g.update(criteria={}, count=0)
            else:
                g["count"] = self._conn.execute(
                    "SELECT COUNT(*) FROM paper_groups WHERE group_id=?",
                    (g["id"],)).fetchone()[0]
            out.append(g)
        return out

    #: why a paper is marked as not obtainable (the human picks; never guessed)
    SKIP_KINDS = ("needs_payment", "needs_login", "no_access", "other")

    @_locked
    def group_by_name(self, name: str) -> dict | None:
        """Manual group by exact name (None when absent)."""
        r = self._conn.execute("SELECT * FROM groups WHERE name=?",
                               (name.strip(),)).fetchone()
        return dict(r) if r else None

    def group_id_by_name(self, name: str, create: bool = False) -> int | None:
        g = self.group_by_name(name)
        if g:
            return int(g["id"])
        return self.create_group(name) if create else None

    @_locked
    def paper_skip(self, paper_id: int) -> dict | None:
        r = self._conn.execute("SELECT * FROM paper_skips WHERE paper_id=?",
                               (paper_id,)).fetchone()
        return dict(r) if r else None

    @_locked
    def paper_skips(self) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT s.*, p.title FROM paper_skips s "
            "LEFT JOIN papers p ON p.id = s.paper_id ORDER BY s.paper_id")]

    @_locked
    def skipped_paper_ids(self) -> set[int]:
        return {int(r[0]) for r in self._conn.execute(
            "SELECT paper_id FROM paper_skips")}

    def set_paper_skip(self, paper_id: int, kind: str, reason: str = "",
                       source: str = "human") -> None:
        if kind not in self.SKIP_KINDS:
            raise ValueError(f"kind must be one of {self.SKIP_KINDS}")
        if not self.paper_row(paper_id):
            raise KeyError(f"paper {paper_id} not found")
        ts = now()
        with self.tx() as c:
            row = c.execute("SELECT paper_id FROM paper_skips WHERE paper_id=?",
                            (paper_id,)).fetchone()
            if row:
                c.execute("UPDATE paper_skips SET kind=?, reason=?, source=?, "
                          "updated_at=? WHERE paper_id=?",
                          (kind, reason, source, ts, paper_id))
            else:
                c.execute("INSERT INTO paper_skips(paper_id, kind, reason, "
                          "source, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                          (paper_id, kind, reason, source, ts, ts))

    def clear_paper_skip(self, paper_id: int) -> bool:
        with self.tx() as c:
            cur = c.execute("DELETE FROM paper_skips WHERE paper_id=?",
                            (paper_id,))
            return cur.rowcount > 0

    def group_paper_ids(self, group_id: int) -> list[int]:
        g = self.group_row(group_id)
        if not g:
            return []
        if g["kind"] == "smart":
            try:
                return self.smart_matches(json.loads(g["criteria"] or "{}"))
            except json.JSONDecodeError:
                return []
        with self._lock:
            return [int(r[0]) for r in self._conn.execute(
                "SELECT paper_id FROM paper_groups WHERE group_id=? "
                "ORDER BY paper_id", (group_id,))]

    def group_add_papers(self, group_id: int, paper_ids: list[int]) -> int:
        if not self.group_row(group_id):
            raise KeyError("group not found")
        n = 0
        with self.tx() as c:
            for pid in paper_ids:
                if c.execute("SELECT 1 FROM papers WHERE id=?", (pid,)).fetchone():
                    c.execute("INSERT OR IGNORE INTO paper_groups(paper_id, "
                              "group_id) VALUES(?,?)", (pid, group_id))
                    n += 1
        return n

    def group_remove_papers(self, group_id: int, paper_ids: list[int]) -> int:
        n = 0
        with self.tx() as c:
            for pid in paper_ids:
                cur = c.execute("DELETE FROM paper_groups WHERE paper_id=? "
                                "AND group_id=?", (pid, group_id))
                n += cur.rowcount
        return n

    @_locked
    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,))]

    def record_api_call(self, service: str, paper_id: int | None, purpose: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO api_usage(service, paper_id, purpose, called_at) "
                      "VALUES(?,?,?,?)", (service, paper_id, purpose, now()))

    @_locked
    def api_usage_stats(self) -> dict[str, int]:
        return {r["service"]: r["n"] for r in self._conn.execute(
            "SELECT service, COUNT(*) AS n FROM api_usage GROUP BY service")}

    # ---------------- phase-3: AI run bookkeeping ---------------------------

    def record_ai_run(self, paper_id: int | None, kind: str, model: str,
                      prompt_version: str, status: str, detail: str,
                      input_chars: int, output_chars: int) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO ai_runs(paper_id, kind, model, prompt_version, "
                "status, detail, input_chars, output_chars, created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (paper_id, kind, model, prompt_version, status,
                 detail[:500], input_chars, output_chars, now()))
            return int(cur.lastrowid)

    def save_ai_output(self, paper_id: int, kind: str, content: str,
                       model: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM ai_outputs WHERE paper_id=? AND kind=?",
                      (paper_id, kind))
            c.execute("INSERT INTO ai_outputs(paper_id, kind, content, model, "
                      "created_at) VALUES(?,?,?,?,?)",
                      (paper_id, kind, content, model, now()))

    @_locked
    def get_ai_output(self, paper_id: int, kind: str) -> dict | None:
        r = self._conn.execute(
            "SELECT content, model, created_at FROM ai_outputs "
            "WHERE paper_id=? AND kind=?", (paper_id, kind)).fetchone()
        return dict(r) if r else None

    # ---------------- phase-3: similar-paper recommendation -------------------

    @staticmethod
    def _sim_tokens(text: str) -> set[str]:
        """Latin words (len>2) + CJK char bigrams - dependency-free features."""
        out = {w for w in re.split(r"\W+", (text or "").lower()) if len(w) > 2}
        cjk = "".join(re.findall(r"[\u4e00-\u9fff]", text or ""))
        out.update(cjk[i:i + 2] for i in range(len(cjk) - 1))
        return out

    def similar_papers(self, paper_id: int, top: int = 5) -> list[dict]:
        """Top-N similar papers: weighted token-Jaccard over title (0.5),
        abstract (0.3) and keywords (0.2), +0.1 same-journal bonus (capped
        at 1.0). TF-IDF/embedding-free by design (task allows lightweight);
        scores are comparable within one target paper."""
        target = self._paper_detail(paper_id)

        def feats(p: dict) -> tuple[set[str], set[str], set[str]]:
            kw = p.get("keywords") or []
            if isinstance(kw, str):
                try:
                    kw = json.loads(kw)
                except json.JSONDecodeError:
                    kw = []
            return (self._sim_tokens(p.get("title") or ""),
                    self._sim_tokens(p.get("abstract") or ""),
                    self._sim_tokens(" ".join(kw)))

        t_title, t_abs, t_kw = feats(target)
        t_kw = t_kw or self._sim_tokens(" ".join(target.get("tags") or []))
        out = []
        for r in self.list_papers(sort="title_asc"):
            if r["id"] == paper_id:
                continue
            o_title, o_abs, o_kw = feats(r)
            o_kw = o_kw or self._sim_tokens(" ".join(r.get("tags") or []))

            def jac(a: set, b: set) -> float:
                return len(a & b) / max(len(a | b), 1) if (a or b) else 0.0

            score = (0.5 * jac(t_title, o_title)
                     + 0.3 * jac(t_abs, o_abs)
                     + 0.2 * jac(t_kw, o_kw))
            if target.get("journal") and target["journal"] == r.get("journal"):
                score += 0.1
            if score > 0:
                out.append({"paper_id": r["id"],
                            "title": r["title"] or r["folder"],
                            "year": r["year"], "folder": r["folder"],
                            "journal": r.get("journal"),
                            "score": round(min(score, 1.0), 3)})
        out.sort(key=lambda x: (-x["score"], x["title"]))
        return out[:top]

    @_locked
    def ai_stats(self) -> dict:
        one = lambda q: self._conn.execute(q).fetchone()[0]  # noqa: E731
        by_kind = [dict(r) for r in self._conn.execute(
            "SELECT kind, COUNT(*) n FROM ai_runs GROUP BY kind")]
        return {"runs": one("SELECT COUNT(*) FROM ai_runs"),
                "errors": one("SELECT COUNT(*) FROM ai_runs WHERE status='error'"),
                "by_kind": by_kind}

    # ---------------- phase-2: duplicate handling ----------------

    def suspected_pairs(self, min_score: float = 0.65) -> list[dict]:
        """Paper pairs that look like the same work.

        Two sources of pairing: (1) identical normalized DOI - always listed
        with score 1.0 (strongest evidence, title may differ); (2) title
        token overlap >= min_score. identical-DOI pairs are not duplicated
        in the title pass.
        """
        import re as _re
        from itertools import combinations

        def toks(t):
            return {w for w in _re.split(r"\W+", (t or "").lower()) if len(w) > 2}

        papers = [(r["id"], r["title"], r["folder"], r["year"],
                   r["doi_normalized"], r["pdf_status"], r["md_status"])
                  for r in self.list_papers(sort="title_asc")]
        out = []
        seen_doi_pairs = set()

        def brief(p):
            return {"id": p[0], "title": p[1], "folder": p[2], "year": p[3],
                    "doi": p[4], "pdf_status": p[5], "md_status": p[6]}

        # (1) same-DOI pairs (score 1.0, regardless of title similarity)
        by_doi: dict[str, list] = {}
        for p in papers:
            if p[4]:
                by_doi.setdefault(p[4], []).append(p)
        for doi, group in by_doi.items():
            for x, y in combinations(group, 2):
                out.append({"score": 1.0, "same_doi": True,
                            "a": brief(x), "b": brief(y)})
                seen_doi_pairs.add((x[0], y[0]))
        # (2) title-similarity pairs
        for a_, b_ in combinations(papers, 2):
            if (a_[0], b_[0]) in seen_doi_pairs or (a_[4] and a_[4] == b_[4]):
                continue
            if not (a_[1] and b_[1]):
                continue
            sa, sb = toks(a_[1]), toks(b_[1])
            if not sa or not sb:
                continue
            score = len(sa & sb) / max(len(sa | sb), 1)
            if score < min_score:
                continue
            out.append({"score": round(score, 3), "same_doi": False,
                        "a": brief(a_), "b": brief(b_)})
        out.sort(key=lambda x: (-x["score"], x["a"]["folder"]))
        return out

    @_locked
    def duplicate_file_groups(self) -> list[dict]:
        """Same-sha256 file groups with per-file paper/folder context."""
        groups: dict[str, list[dict]] = {}
        for r in self._conn.execute(
                "SELECT f.id, f.sha256, f.size, f.kind, f.rel_path, f.status, "
                "f.paper_id, p.folder FROM files f "
                "JOIN papers p ON p.id=f.paper_id WHERE COALESCE(f.managed,0)=0 ORDER BY p.folder, f.rel_path"):
            groups.setdefault(r["sha256"], []).append(dict(r))
        out = []
        for sha, files in groups.items():
            if len(files) > 1:
                out.append({"sha256": sha, "size": files[0]["size"],
                            "files": files})
        out.sort(key=lambda g: (-g["size"], g["sha256"]))
        return out

    def set_file_managed(self, file_id: int, managed: int) -> bool:
        if self.is_v2:
            with self.tx() as c:
                cur = c.execute(
                    "UPDATE files_legacy SET managed=? WHERE id=?",
                    (1 if managed else 0, file_id))
                return cur.rowcount > 0
        with self.tx() as c:
            cur = c.execute("UPDATE files SET managed=? WHERE id=?",
                            (1 if managed else 0, file_id))
            return cur.rowcount > 0

    @_locked
    def file_sha_exists(self, sha: str, kind: str = "pdf") -> bool:
        if self.is_v2:
            return bool(self._conn.execute(
                "SELECT 1 FROM paper_assets pa JOIN assets a "
                "ON a.asset_id=pa.asset_id WHERE a.sha256=? AND a.kind=? "
                "AND pa.status<>'superseded' LIMIT 1", (sha, kind)).fetchone())
        return bool(self._conn.execute(
            "SELECT 1 FROM files WHERE sha256=? AND kind=? LIMIT 1",
            (sha, kind)).fetchone())

    @_locked
    def unique_folder_key(self, base: str, import_root: str) -> str:
        """Sanitize a folder key; append -2, -3... on collisions."""
        import re as _re
        key = _re.sub(r"[<>:\"/\\|?*]", "_", base).strip(" .")[:120] or "unnamed"
        n, cand = 1, key
        while self._conn.execute(
                "SELECT 1 FROM papers WHERE import_root=? AND folder=? LIMIT 1",
                (import_root, cand)).fetchone():
            n += 1
            cand = f"{key}-{n}"
        return cand

    def set_file_status(self, file_id: int, status: str) -> bool:
        if status not in ("indexed", "duplicate", "ignored"):
            raise ValueError(f"invalid file status {status!r}")
        if self.is_v2:
            triggers: list[str] = []
            with self._immediate_tx() as c:
                row = c.execute(
                    "SELECT pa.link_id, pa.status, pa.paper_id, a.kind "
                    "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                    "WHERE pa.legacy_file_id=?", (file_id,)).fetchone()
                if not row:
                    row = c.execute(
                        "SELECT pa.link_id, pa.status, pa.paper_id, a.kind "
                        "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
                        "WHERE pa.link_id=?", (file_id,)).fetchone()
                if not row or row["status"] == "superseded":
                    return False
                cur = c.execute(
                    "UPDATE paper_assets SET status=? "
                    "WHERE link_id=? AND status<>'superseded'",
                    (status, row["link_id"]))
                if cur.rowcount > 0:
                    legacy = c.execute(
                        "SELECT legacy_file_id FROM paper_assets WHERE link_id=?",
                        (row["link_id"],)).fetchone()
                    if legacy and legacy["legacy_file_id"] is not None:
                        c.execute(
                            "UPDATE files_legacy SET status=? WHERE id=?",
                            (status, legacy["legacy_file_id"]))
                    if row["kind"] == "md":
                        indexing.mark_body_stale_in_tx(c, int(row["paper_id"]))
                        res = indexing.rebuild_body_in_tx(
                            self._asset_store_for(), c, int(row["paper_id"]))
                        triggers = res.get("triggers") or []
                updated = cur.rowcount > 0
            for aid in triggers:
                try:
                    self.validate_asset(aid, fanout=True)
                except Exception:
                    pass
            return updated
        with self.tx() as c:
            cur = c.execute("UPDATE files SET status=? WHERE id=?", (status, file_id))
            return cur.rowcount > 0

    # ---------------- phase-2/4: merge + undo (2.0-a.2) ---------------------

    def _prov_row(self, c: sqlite3.Connection, paper_id: int,
                  field: str) -> dict | None:
        r = c.execute(
            "SELECT field, value, source, confidence, updated_at "
            "FROM metadata_provenance WHERE paper_id=? AND field=?",
            (paper_id, field)).fetchone()
        return dict(r) if r else None

    @staticmethod
    def _cmp_val(v: Any) -> Any:
        if isinstance(v, list):
            return [str(x) for x in v]
        if v is None:
            return None
        return str(v)

    def _authors_list(self, c: sqlite3.Connection, paper_id: int) -> list[str]:
        return [r["name"] for r in c.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))]

    def _tag_records(self, c: sqlite3.Connection, paper_id: int) -> list[dict]:
        rows = c.execute(
            "SELECT t.name, pt.source, pt.source_ref FROM paper_tags pt "
            "JOIN tags t ON t.id=pt.tag_id WHERE pt.paper_id=? "
            "ORDER BY t.name", (paper_id,)).fetchall()
        return [{"name": r["name"], "source": r["source"] or "legacy",
                 "source_ref": r["source_ref"]} for r in rows]

    def _snap_links(self, c: sqlite3.Connection, paper_id: int,
                    store) -> list[dict]:
        rows = c.execute(
            "SELECT pa.link_id, pa.legacy_file_id, pa.paper_id, pa.asset_id, "
            "pa.role, pa.search_enabled, pa.status, pa.rel_path, pa.created_at, "
            "a.kind AS asset_kind, a.sha256 AS asset_sha256, "
            "a.size AS asset_size, a.storage_rel AS asset_storage_rel, "
            "a.origin_path AS asset_origin_path, a.status AS asset_status "
            "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.paper_id=? ORDER BY pa.link_id", (paper_id,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                exists = bool(store.resolve_asset_path({
                    "asset_id": d["asset_id"],
                    "storage_rel": d["asset_storage_rel"],
                    "origin_path": d["asset_origin_path"]}))
            except Exception:
                exists = False
            out.append({
                "link_id": int(d["link_id"]),
                "legacy_file_id": d["legacy_file_id"],
                "paper_id": int(d["paper_id"]),
                "asset_id": d["asset_id"],
                "role": d["role"],
                "search_enabled": int(d["search_enabled"] or 0),
                "status": d["status"],
                "rel_path": d["rel_path"],
                "created_at": d["created_at"],
                "asset_kind": d["asset_kind"],
                "asset_sha256": d["asset_sha256"],
                "asset_size": int(d["asset_size"]),
                "asset_status": d["asset_status"],
                "asset_storage_rel": d["asset_storage_rel"],
                "asset_origin_path": d["asset_origin_path"],
                "asset_exists": exists,
                "moved": False,
                "moved_role": None,
                "moved_rel_path": None,
            })
        return out

    @staticmethod
    def _path_key_any(rel: str) -> str:
        try:
            norm = pathnorm.normalize_rel_path(rel, label="rel_path")
        except pathnorm.PathValidationError:
            norm = str(rel).replace("\\", "/")
        return pathnorm.path_key(norm)

    @staticmethod
    def _renamed_rel_path(rel: str, n: int) -> str:
        """Deterministic .2/.3 rename using pathnorm (POSIX + casefold)."""
        try:
            norm = pathnorm.normalize_rel_path(rel, label="rel_path")
        except pathnorm.PathValidationError as e:
            raise ValueError(
                f"cannot safely rename rel_path {rel!r}: {e}") from e
        parent, _, name = norm.rpartition("/")
        if "." in name and not name.startswith("."):
            base, ext = name.rsplit(".", 1)
            ext = "." + ext
        else:
            base, ext = name, ""
        new_name = f"{base}.{n}{ext}"
        cand = f"{parent}/{new_name}" if parent else new_name
        try:
            return pathnorm.normalize_rel_path(cand, label="rel_path")
        except pathnorm.PathValidationError as e:
            raise ValueError(
                f"cannot safely rename rel_path {rel!r}: {e}") from e

    def _refresh_statuses_in_tx(self, c: sqlite3.Connection,
                                paper_id: int) -> None:
        """Recompute pdf/md_status from active links without touching
        updated_at (undo restores the dropped row byte-for-byte)."""
        row = c.execute("SELECT pdf_status, md_status FROM papers WHERE id=?",
                        (paper_id,)).fetchone()
        if not row:
            return

        def has(kind: str) -> bool:
            return bool(c.execute(
                "SELECT 1 FROM paper_assets pa JOIN assets a "
                "ON a.asset_id=pa.asset_id WHERE pa.paper_id=? AND a.kind=? "
                "AND pa.status<>'superseded' LIMIT 1",
                (paper_id, kind)).fetchone())

        new_pdf = "available" if has("pdf") else "missing"
        new_md = "available" if has("md") else "missing"
        if row["pdf_status"] != new_pdf or row["md_status"] != new_md:
            c.execute("UPDATE papers SET pdf_status=?, md_status=? WHERE id=?",
                      (new_pdf, new_md, paper_id))

    def merge_papers(self, keep_id: int, drop_id: int) -> dict:
        """Merge drop INTO keep in ONE transaction (schema v2 only).

        Files/links move in the database only; originals on disk are never
        touched.  Empty metadata fields are filled under the normal
        provenance guards, tags are unioned with source metadata, notes are
        appended unless the keeper's notes are manual, the dropped row is
        deleted and every business row is stored in a canonical, hashed
        snapshot so :meth:`undo_merge` can restore it exactly.
        """
        if not self.is_v2:
            raise ValueError(
                "merge_papers requires schema v2; run the explicit "
                "lithub.migrations.migrate_database migration first")
        keep_id, drop_id = int(keep_id), int(drop_id)
        if keep_id == drop_id:
            raise ValueError("cannot merge a paper into itself")
        store = self._asset_store_for()
        triggers: list[str] = []
        with self._immediate_tx() as c:
            keep_r = c.execute("SELECT * FROM papers WHERE id=?",
                               (keep_id,)).fetchone()
            drop_r = c.execute("SELECT * FROM papers WHERE id=?",
                               (drop_id,)).fetchone()
            if not keep_r or not drop_r:
                raise KeyError("paper not found")
            keep = dict(keep_r)
            drop = dict(drop_r)
            keep_authors = self._authors_list(c, keep_id)
            drop_authors = self._authors_list(c, drop_id)
            drop_provenance = [dict(r) for r in c.execute(
                "SELECT field, value, source, confidence, updated_at "
                "FROM metadata_provenance WHERE paper_id=? ORDER BY field",
                (drop_id,))]
            keep_tags_before = self._tag_records(c, keep_id)
            drop_tags = self._tag_records(c, drop_id)
            drop_groups = [int(r[0]) for r in c.execute(
                "SELECT group_id FROM paper_groups WHERE paper_id=? "
                "ORDER BY group_id", (drop_id,))]
            skip_r = c.execute(
                "SELECT kind, reason, source, created_at, updated_at "
                "FROM paper_skips WHERE paper_id=?", (drop_id,)).fetchone()
            drop_skip = dict(skip_r) if skip_r else None
            drop_ai = [dict(r) for r in c.execute(
                "SELECT id, paper_id, kind, content, model, created_at "
                "FROM ai_outputs WHERE paper_id=? ORDER BY id", (drop_id,))]
            keep_links = self._snap_links(c, keep_id, store)
            drop_links = self._snap_links(c, drop_id, store)
            keep_fts = indexing._current_fts_row(c, keep_id)
            keep_body = (keep_fts["md_body"] or "") if keep_fts else ""
            drop_fts = indexing._current_fts_row(c, drop_id)
            drop_body = (drop_fts["md_body"] or "") if drop_fts else ""
            merge_id = int(c.execute(
                "SELECT COALESCE(MAX(id),0)+1 FROM merge_log").fetchone()[0])
            merge_ref = f"merge_log:{merge_id}"

            # ---- 1) move active drop links (dedup by sha, deterministic rename)
            existing_keys: dict[str, set[str]] = {}
            keep_shas: set[str] = set()
            keep_primary_kinds: set[str] = set()
            for kl in keep_links:
                if kl["status"] != "superseded":
                    existing_keys.setdefault(kl["asset_kind"], set()).add(
                        self._path_key_any(kl["rel_path"]))
                    keep_shas.add(kl["asset_sha256"])
                    if kl["role"] == "primary":
                        keep_primary_kinds.add(kl["asset_kind"])
            moved = 0
            skipped_same_sha = 0
            renamed: list[tuple[str, str]] = []
            for dl in drop_links:
                if dl["status"] == "superseded" or dl["role"] == "previous":
                    continue
                if dl["asset_sha256"] in keep_shas:
                    skipped_same_sha += 1
                    continue
                kind = dl["asset_kind"]
                base_rel = dl["rel_path"]
                keys = existing_keys.setdefault(kind, set())
                rel = base_rel
                key = self._path_key_any(base_rel)
                if key in keys:
                    n = 2
                    while True:
                        cand = self._renamed_rel_path(base_rel, n)
                        ckey = pathnorm.path_key(cand)
                        if ckey not in keys:
                            rel, key = cand, ckey
                            break
                        n += 1
                if rel != base_rel:
                    renamed.append((base_rel, rel))
                new_role = dl["role"]
                if new_role == "primary" and kind in keep_primary_kinds:
                    new_role = "supplement"
                if new_role == "primary":
                    keep_primary_kinds.add(kind)
                c.execute(
                    "UPDATE paper_assets SET paper_id=?, role=?, rel_path=? "
                    "WHERE link_id=?",
                    (keep_id, new_role, rel, dl["link_id"]))
                dl["moved"] = True
                dl["moved_role"] = new_role
                dl["moved_rel_path"] = rel
                keys.add(key)
                keep_shas.add(dl["asset_sha256"])
                moved += 1

            # ---- 2) fill only EMPTY keeper metadata from the dropped record
            fill_records: list[dict] = []
            filled_fields: list[str] = []
            candidates: list[tuple[str, Any]] = [
                ("title", drop.get("title")),
                ("year", drop.get("year")),
                ("journal", drop.get("journal")),
                ("volume", drop.get("volume")),
                ("issue", drop.get("issue")),
                ("pages", drop.get("pages")),
                ("doi", drop.get("doi")),
                ("abstract", drop.get("abstract")),
                ("authors", drop_authors),
            ]
            for field, value in candidates:
                if value in (None, "", []):
                    continue
                cur_val = (list(keep_authors) if field == "authors"
                           else keep.get(field))
                if cur_val not in (None, "", []):
                    continue
                old_val = list(keep_authors) if field == "authors" else keep.get(field)
                old_prov = self._prov_row(c, keep_id, field)
                # duplicated in fill_records for audit; must equal
                # keep.row_before.doi_normalized (checked by validation)
                old_doi_norm = keep.get("doi_normalized")
                if not self._set_field_in_tx(c, keep_id, field, value,
                                             "merge", 0.5):
                    continue
                new_prov = self._prov_row(c, keep_id, field)
                stored = (json.dumps(value, ensure_ascii=False)
                          if isinstance(value, list) else str(value))
                written_prov_val = ((new_prov or {}).get("value") or stored)
                fill_records.append({
                    "field": field,
                    "old_value": old_val,
                    "old_doi_normalized": old_doi_norm,
                    "old_provenance": old_prov,
                    "written_value": value,
                    "written_provenance_value": written_prov_val,
                    "written_provenance_source": "merge",
                    "written_provenance_confidence": 0.5,
                })
                filled_fields.append(field)

            # ---- 3) tag union with source metadata -------------------------
            keep_tag_names = {t["name"] for t in keep_tags_before}
            added_tags: list[dict] = []
            for t in sorted(drop_tags, key=lambda x: x["name"]):
                if t["name"] in keep_tag_names:
                    continue
                if self._add_tag_in_tx(c, keep_id, t["name"], "merge",
                                       merge_ref):
                    added_tags.append({"name": t["name"], "source": "merge",
                                       "source_ref": merge_ref})
                    keep_tag_names.add(t["name"])

            # ---- 4) notes (manual provenance is never overwritten) ---------
            notes_before = keep.get("notes") or ""
            drop_notes = drop.get("notes") or ""
            notes_prov = self._prov_row(c, keep_id, "notes")
            notes_manual = bool(notes_prov and
                                notes_prov.get("source") == "manual")
            if drop_notes.strip() and not notes_manual:
                merged_notes = (notes_before +
                                ("\n" if notes_before else "") +
                                f"[merged from {drop['folder']}] " + drop_notes)
                notes_after = merged_notes
                notes_applied = True
                c.execute("UPDATE papers SET notes=?, updated_at=? WHERE id=?",
                          (merged_notes, now(), keep_id))
                indexing.mark_metadata_stale_in_tx(c, keep_id)
            else:
                notes_after = notes_before
                notes_applied = False

            from .services import reading_history
            reading_history.move_in_tx(c, merge_id, keep_id, drop_id)

            # ---- 5) delete dropped paper (business rows; audit refs cleaned)
            c.execute("UPDATE jobs SET paper_id=NULL WHERE paper_id=?",
                      (drop_id,))
            c.execute("DELETE FROM papers WHERE id=?", (drop_id,))
            c.execute("DELETE FROM ai_outputs WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM paper_authors WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM paper_tags WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM paper_assets WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM paper_groups WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM paper_skips WHERE paper_id=?", (drop_id,))
            c.execute("DELETE FROM papers_fts WHERE papers_id=?", (drop_id,))
            c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (drop_id,))
            if indexing._has_table(c, "paper_index_status"):
                c.execute("DELETE FROM paper_index_status WHERE paper_id=?",
                          (drop_id,))

            # ---- 6) rebuild derived state of the keeper --------------------
            self._refresh_statuses_in_tx(c, keep_id)
            indexing.reindex_metadata_in_tx(c, keep_id, touch_status=True)
            rb = indexing.rebuild_body_in_tx(store, c, keep_id)
            triggers.extend(rb.get("triggers") or [])

            # ---- 7) canonical hashed snapshot + merge_log + audit job ------
            snap, snap_text, snap_sha = merge_snapshot.build_snapshot(
                merge_log_id=merge_id, keep_row_before=keep, drop_row=drop,
                kept_folder=keep["folder"], dropped_folder=drop["folder"],
                drop_provenance=drop_provenance, drop_authors=drop_authors,
                drop_tags=drop_tags, drop_links=drop_links,
                drop_groups=drop_groups, drop_skip=drop_skip,
                drop_ai_outputs=drop_ai, drop_body=drop_body,
                keep_authors_before=keep_authors,
                keep_tags_before=keep_tags_before,
                keep_added_tags=added_tags,
                keep_notes_before=notes_before, keep_notes_after=notes_after,
                keep_notes_applied=notes_applied,
                keep_fill_records=fill_records, keep_body_before=keep_body)
            cur = c.execute(
                "INSERT INTO merge_log(id, keep_id, drop_id, kept_folder, "
                "dropped_folder, snapshot, undone, created_at, snapshot_version, "
                "merge_algo_version, schema_version, snapshot_sha256) "
                "VALUES(?,?,?,?,?,?,0,?,?,?,?,?)",
                (merge_id, keep_id, drop_id, keep["folder"], drop["folder"],
                 snap_text, now(), snap["version"],
                 snap["merge_algo_version"], snap["schema_version"],
                 snap_sha))
            if cur.lastrowid is not None and int(cur.lastrowid) != merge_id:
                raise RuntimeError("merge_log id drifted inside transaction")
            self._create_job_in_tx(
                c, "merge", keep_id, "done",
                f"kept={keep['folder']}; dropped={drop['folder']}; "
                f"moved={moved} skipped_same_sha={skipped_same_sha} "
                f"filled={filled_fields}; merge_log#{merge_id}")
            result = {
                "kept": keep["folder"], "dropped": drop["folder"],
                "files_moved": moved,
                "files_skipped_same_sha": skipped_same_sha,
                "relpath_renamed": renamed,
                "fields_filled": filled_fields,
                "merge_log_id": merge_id,
            }
        for aid in triggers:
            try:
                self.validate_asset(aid, fanout=True)
            except Exception:
                pass
        return result

    def _precheck_undo(self, c: sqlite3.Connection, row: dict, snap: dict) -> None:
        keep_id = int(snap["keep_id"])
        drop_id = int(snap["drop_id"])
        if row.get("keep_id") is not None and int(row["keep_id"]) != keep_id:
            raise ValueError("cannot undo: snapshot keep_id mismatch")
        if row.get("drop_id") is not None and int(row["drop_id"]) != drop_id:
            raise ValueError("cannot undo: snapshot drop_id mismatch")
        if not c.execute("SELECT 1 FROM papers WHERE id=?", (keep_id,)).fetchone():
            raise ValueError("cannot undo: kept paper no longer exists")
        if c.execute("SELECT 1 FROM papers WHERE id=?", (drop_id,)).fetchone():
            raise ValueError(f"cannot undo: paper id {drop_id} already exists")
        old = snap["drop"]["row"]
        conflict = c.execute(
            "SELECT id FROM papers WHERE import_root=? AND folder=? AND id<>?",
            (old["import_root"], old["folder"], drop_id)).fetchone()
        if conflict:
            raise ValueError(
                f"cannot undo: folder {old['folder']!r} is already used by "
                f"paper {conflict['id']}")
        if c.execute("SELECT 1 FROM paper_skips WHERE paper_id=?",
                     (drop_id,)).fetchone():
            raise ValueError(f"cannot undo: paper_skips row for {drop_id} exists")
        for gid in snap["drop"]["groups"]:
            if not c.execute("SELECT 1 FROM groups WHERE id=?", (gid,)).fetchone():
                raise ValueError(
                    f"cannot undo: group {gid} was deleted; cannot restore "
                    f"membership completely")
        for ao in snap["drop"]["ai_outputs"]:
            if c.execute("SELECT 1 FROM ai_outputs WHERE id=?",
                         (ao["id"],)).fetchone():
                raise ValueError(
                    f"cannot undo: ai_outputs id {ao['id']} is no longer free")
        for dl in snap["drop"]["links"]:
            lid = int(dl["link_id"])
            aid = dl["asset_id"]
            asset = c.execute("SELECT asset_id, kind, sha256, size FROM assets "
                              "WHERE asset_id=?", (aid,)).fetchone()
            if not asset:
                raise ValueError(f"cannot undo: asset {aid} no longer exists")
            if (asset["kind"] != dl["asset_kind"] or
                    asset["sha256"] != dl["asset_sha256"] or
                    int(asset["size"]) != int(dl["asset_size"])):
                raise ValueError(
                    f"cannot undo: asset {aid} no longer matches the snapshot")
            existing = c.execute(
                "SELECT pa.*, a.kind FROM paper_assets pa JOIN assets a "
                "ON a.asset_id=pa.asset_id WHERE pa.link_id=?",
                (lid,)).fetchone()
            if dl["moved"]:
                if not existing:
                    raise ValueError(
                        f"cannot undo: moved link {lid} was deleted after merge")
                if int(existing["paper_id"]) != keep_id:
                    raise ValueError(
                        f"cannot undo: link {lid} belongs to another paper")
                if (existing["asset_id"] != aid or
                        existing["legacy_file_id"] != dl["legacy_file_id"] or
                        existing["role"] != dl["moved_role"] or
                        existing["rel_path"] != dl["moved_rel_path"] or
                        int(existing["search_enabled"] or 0) != dl["search_enabled"] or
                        existing["status"] != dl["status"] or
                        existing["created_at"] != dl["created_at"]):
                    raise ValueError(
                        f"cannot undo: link {lid} was modified after merge")
            else:
                if existing:
                    raise ValueError(
                        f"cannot undo: link id {lid} is already used")
            leg = dl["legacy_file_id"]
            if leg is not None:
                legrow = c.execute(
                    "SELECT link_id FROM paper_assets WHERE legacy_file_id=?",
                    (int(leg),)).fetchone()
                allowed = lid if dl["moved"] else -1
                if legrow and int(legrow["link_id"]) != allowed:
                    raise ValueError(
                        f"cannot undo: legacy_file_id {leg} already mapped")
                if not c.execute("SELECT 1 FROM files_legacy WHERE id=?",
                                 (int(leg),)).fetchone():
                    raise ValueError(
                        f"cannot undo: files_legacy row {leg} is missing")

    def undo_merge(self, merge_log_id: int) -> dict:
        """Undo a merge in ONE transaction (schema v2 only).

        Snapshot is validated/migrated/hash-checked first; all conflicts
        (paper/folder/link ids, modified moved links, groups, ai_outputs)
        are detected before any write and raise ValueError (HTTP 409) while
        leaving undone=0.  Business data is restored exactly, audit rows are
        append-only (new merge_undo job; old jobs are not rewritten), and FTS
        rows + statuses are rebuilt from the restored active links.
        """
        if not self.is_v2:
            raise ValueError(
                "undo_merge requires schema v2; run the explicit "
                "lithub.migrations.migrate_database migration first")
        merge_log_id = int(merge_log_id)
        store = self._asset_store_for()
        triggers: list[str] = []
        with self._immediate_tx() as c:
            row_r = c.execute("SELECT * FROM merge_log WHERE id=?",
                              (merge_log_id,)).fetchone()
            if not row_r:
                raise KeyError(f"merge_log {merge_log_id} not found")
            row = dict(row_r)
            if row["undone"]:
                raise ValueError(f"merge_log {merge_log_id} already undone")
            loaded = merge_snapshot.load_merge_snapshot(row["snapshot"], row)
            snap = loaded["snapshot"]
            self._precheck_undo(c, row, snap)
            keep_id = int(snap["keep_id"])
            drop_id = int(snap["drop_id"])
            merge_ref = f"merge_log:{merge_log_id}"
            keep_snap = snap["keep"]
            drop_snap = snap["drop"]

            # ---- 1) revert keeper fields only when still at merge state ----
            reverted_any = False
            for rec in keep_snap["fill_records"]:
                field = rec["field"]
                prov = self._prov_row(c, keep_id, field)
                if (not prov or prov.get("source") != "merge" or
                        prov.get("value") != rec["written_provenance_value"] or
                        float(prov.get("confidence")) !=
                        float(rec["written_provenance_confidence"])):
                    continue
                if field == "authors":
                    cur_val = self._authors_list(c, keep_id)
                    if cur_val != rec["written_value"]:
                        continue
                    self._set_authors(c, keep_id, rec["old_value"])
                elif field == "doi":
                    rrow = c.execute(
                        "SELECT doi, doi_normalized FROM papers WHERE id=?",
                        (keep_id,)).fetchone()
                    if (rrow["doi"] != rec["written_value"] or
                            rrow["doi_normalized"] !=
                            normalize_doi(rec["written_value"])):
                        continue
                    c.execute(
                        "UPDATE papers SET doi=?, doi_normalized=? WHERE id=?",
                        (rec["old_value"], rec["old_doi_normalized"], keep_id))
                else:
                    rrow = c.execute(
                        f"SELECT {field} FROM papers WHERE id=?",
                        (keep_id,)).fetchone()
                    if rrow is None or rrow[0] != rec["written_value"]:
                        continue
                    c.execute(f"UPDATE papers SET {field}=? WHERE id=?",
                              (rec["old_value"], keep_id))
                c.execute(
                    "DELETE FROM metadata_provenance WHERE paper_id=? AND field=?",
                    (keep_id, field))
                old_prov = rec["old_provenance"]
                if old_prov:
                    c.execute(
                        "INSERT INTO metadata_provenance(paper_id, field, value, "
                        "source, confidence, updated_at) VALUES(?,?,?,?,?,?)",
                        (keep_id, old_prov["field"], old_prov["value"],
                         old_prov["source"], old_prov["confidence"],
                         old_prov["updated_at"]))
                reverted_any = True
            if reverted_any:
                c.execute("UPDATE papers SET updated_at=? WHERE id=?",
                          (now(), keep_id))

            # ---- 2) notes only when the exact merged text is untouched ----
            cur_notes = c.execute("SELECT notes FROM papers WHERE id=?",
                                  (keep_id,)).fetchone()["notes"] or ""
            if (cur_notes == keep_snap["notes_after"] and
                    cur_notes != keep_snap["notes_before"]):
                c.execute("UPDATE papers SET notes=?, updated_at=? WHERE id=?",
                          (keep_snap["notes_before"], now(), keep_id))

            # ---- 3) remove only tags this merge added and still owns ---------
            before_names = {t["name"] for t in keep_snap["tags_before"]}
            for t in keep_snap["added_tags"]:
                if t["name"] in before_names:
                    continue
                tid = c.execute("SELECT id FROM tags WHERE name=?",
                                (t["name"],)).fetchone()
                if not tid:
                    continue
                link = c.execute(
                    "SELECT source, source_ref FROM paper_tags "
                    "WHERE paper_id=? AND tag_id=?",
                    (keep_id, tid["id"])).fetchone()
                if (link and link["source"] == "merge" and
                        (link["source_ref"] or "") == merge_ref):
                    c.execute(
                        "DELETE FROM paper_tags WHERE paper_id=? AND tag_id=?",
                        (keep_id, tid["id"]))

            # ---- 4) recreate the dropped paper exactly (original id/kind) -
            rowv = drop_snap["row"]
            cols = merge_snapshot.PAPER_COLUMNS
            c.execute(
                f"INSERT INTO papers({', '.join(cols)}) "
                f"VALUES({', '.join('?' * len(cols))})",
                [rowv[col] for col in cols])
            from .services import reading_history
            reading_history.restore_in_tx(c, merge_log_id, keep_id, drop_id)
            for p in drop_snap["provenance"]:
                c.execute(
                    "INSERT INTO metadata_provenance(paper_id, field, value, "
                    "source, confidence, updated_at) VALUES(?,?,?,?,?,?)",
                    (drop_id, p["field"], p["value"], p["source"],
                     p["confidence"], p["updated_at"]))
            if drop_snap["authors"]:
                self._set_authors(c, drop_id, drop_snap["authors"])
            for t in drop_snap["tags"]:
                self._add_tag_in_tx(c, drop_id, t["name"], t["source"],
                                    t["source_ref"])
            for dl in drop_snap["links"]:
                lid = int(dl["link_id"])
                if dl["moved"]:
                    c.execute(
                        "UPDATE paper_assets SET legacy_file_id=?, paper_id=?, "
                        "asset_id=?, role=?, search_enabled=?, status=?, "
                        "rel_path=?, created_at=? WHERE link_id=?",
                        (dl["legacy_file_id"], drop_id, dl["asset_id"],
                         dl["role"], int(dl["search_enabled"]),
                         dl["status"], dl["rel_path"], dl["created_at"], lid))
                else:
                    c.execute(
                        "INSERT INTO paper_assets(link_id, legacy_file_id, "
                        "paper_id, asset_id, role, search_enabled, status, "
                        "rel_path, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                        (lid, dl["legacy_file_id"], drop_id, dl["asset_id"],
                         dl["role"], int(dl["search_enabled"]), dl["status"],
                         dl["rel_path"], dl["created_at"]))
            for gid in drop_snap["groups"]:
                c.execute("INSERT OR IGNORE INTO paper_groups(paper_id, "
                          "group_id) VALUES(?,?)", (drop_id, gid))
            sk = drop_snap["skip"]
            if sk:
                c.execute(
                    "INSERT INTO paper_skips(paper_id, kind, reason, source, "
                    "created_at, updated_at) VALUES(?,?,?,?,?,?)",
                    (drop_id, sk["kind"], sk["reason"], sk["source"],
                     sk["created_at"], sk["updated_at"]))
            for ao in drop_snap["ai_outputs"]:
                c.execute(
                    "INSERT INTO ai_outputs(id, paper_id, kind, content, "
                    "model, created_at) VALUES(?,?,?,?,?,?)",
                    (ao["id"], drop_id, ao["kind"], ao["content"],
                     ao["model"], ao["created_at"]))

            # ---- 5) derived statuses + FTS rebuilt from restored links -----
            # keep's pdf/md status is derived from its active links; the
            # dropped row was restored from the snapshot byte-for-byte
            # (including its original pdf_status/md_status columns).
            self._refresh_statuses_in_tx(c, keep_id)
            for pid in (keep_id, drop_id):
                indexing.reindex_metadata_in_tx(c, pid, touch_status=True)
                rb = indexing.rebuild_body_in_tx(store, c, pid)
                triggers.extend(rb.get("triggers") or [])

            # ---- 6) conditional undone update + append-only audit job ------
            cur = c.execute(
                "UPDATE merge_log SET undone=1 WHERE id=? AND undone=0",
                (merge_log_id,))
            if cur.rowcount != 1:
                raise ValueError(f"merge_log {merge_log_id} already undone")
            self._create_job_in_tx(
                c, "merge_undo", drop_id, "done",
                f"restored {rowv['folder']} (id {drop_id}); "
                f"merge_log#{merge_log_id} reverted")
            result = {
                "restored_paper_id": drop_id,
                "restored_folder": rowv["folder"],
                "kept_paper_id": keep_id,
                "merge_log_id": merge_log_id,
            }
        for aid in triggers:
            try:
                self.validate_asset(aid, fanout=True)
            except Exception:
                pass
        return result

    @_locked
    def list_merges(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._conn.execute(
            "SELECT id, keep_id, drop_id, kept_folder, dropped_folder, undone, "
            "created_at FROM merge_log ORDER BY id DESC LIMIT ?", (limit,))]

    # ------- phase-4: semi-automatic duplicate decisions ----------------------

    def keep_suggestion(self, a: dict, b: dict) -> dict:
        """Which of two same-work records to keep. Criteria (in order):
        PDF+MD complete > newer year > non-pilot folder (P0xx)."""
        def score(p: dict) -> tuple:
            complete = (p.get("pdf_status") == "available"
                        and p.get("md_status") == "available")
            non_pilot = not re.match(r"^P\d{3}$",
                                     p["folder"].split("/")[-1])
            return (1 if complete else 0, p.get("year") or 0, 1 if non_pilot else 0)

        sa, sb = score(a), score(b)
        keep = "a" if sa >= sb else "b"   # ties keep 'a' (older record)
        reasons = []
        ka, kb = (a, b) if keep == "a" else (b, a)
        if (ka["pdf_status"] == "available" and ka["md_status"] == "available") and \
                not (kb["pdf_status"] == "available" and kb["md_status"] == "available"):
            reasons.append("PDF+MD 齐全")
        elif (ka.get("year") or 0) > (kb.get("year") or 0):
            reasons.append("年份更新")
        elif re.match(r"^P\d{3}$", kb["folder"].split("/")[-1]) and \
                not re.match(r"^P\d{3}$", ka["folder"].split("/")[-1]):
            reasons.append("非试运行副本")
        if not reasons:
            reasons.append("综合评分(并列取先入库)")
        return {"keep": keep,
                "keep_folder": ka["folder"],
                "reasons": reasons}

    def auto_mark_duplicate_files(self) -> dict:
        """For every same-sha group: keep the preferred file 'indexed', mark
        the rest 'duplicate' (pure bookkeeping; disk untouched). Preference:
        canonical asset name (paper.pdf / full.md), else lowest file id."""
        groups = self.duplicate_file_groups()
        marked, kept = 0, 0
        for g in groups:
            files = g["files"]
            def pref_key(f):
                canonical = f["rel_path"] in ("paper.pdf", "full.md")
                return (0 if canonical else 1, f["id"])
            chosen = min(files, key=pref_key)
            kept += 1
            for f in files:
                if f["id"] != chosen["id"] and f["status"] != "duplicate":
                    self.set_file_status(f["id"], "duplicate")
                    marked += 1
        self.create_job("dup_files_auto", None, "done",
                        f"groups={len(groups)} marked={marked} kept={kept}")
        return {"groups": len(groups), "files_marked": marked,
                "files_kept_indexed": kept}

    def rollback_duplicate_marks(self) -> dict:
        """Restore every 'duplicate' file row to 'indexed' (undo auto-mark).

        Schema v2 also refreshes derived paper body state for any MD links
        whose status changed (the link status participates in the body source
        descriptor), so restored index state stays consistent.
        """
        if self.is_v2:
            triggers: list[str] = []
            with self._immediate_tx() as c:
                affected_md_papers = [int(r[0]) for r in c.execute(
                    "SELECT DISTINCT pa.paper_id FROM paper_assets pa "
                    "JOIN assets a ON a.asset_id=pa.asset_id "
                    "WHERE pa.status='duplicate' AND a.kind='md' "
                    "ORDER BY pa.paper_id")]
                legacy_ids = [int(r[0]) for r in c.execute(
                    "SELECT legacy_file_id FROM paper_assets "
                    "WHERE status='duplicate' AND legacy_file_id IS NOT NULL")]
                cur = c.execute(
                    "UPDATE paper_assets SET status='indexed' "
                    "WHERE status='duplicate'")
                n = cur.rowcount
                if legacy_ids:
                    c.executemany(
                        "UPDATE files_legacy SET status='indexed' WHERE id=?",
                        [(i,) for i in legacy_ids])
                if affected_md_papers:
                    store = self._asset_store_for()
                    for pid in affected_md_papers:
                        indexing.mark_body_stale_in_tx(c, pid)
                        rb = indexing.rebuild_body_in_tx(store, c, pid)
                        triggers.extend(rb.get("triggers") or [])
            for aid in triggers:
                try:
                    self.validate_asset(aid, fanout=True)
                except Exception:
                    pass
        else:
            with self.tx() as c:
                cur = c.execute("UPDATE files SET status='indexed' "
                                "WHERE status='duplicate'")
                n = cur.rowcount
        self.create_job("dup_files_rollback", None, "done", f"restored={n}")
        return {"files_restored": n}

    @_locked
    def version_conflicts(self) -> list[dict]:
        """Papers holding >1 pdf with DIFFERENT hashes (same work, different
        file versions) - with a suggested primary copy."""
        out = []
        for r in self._conn.execute(
                "SELECT p.id, p.folder, p.title, COUNT(*) n FROM files f "
                "JOIN papers p ON p.id=f.paper_id WHERE f.kind='pdf' AND COALESCE(f.managed,0)=0 "
                "GROUP BY p.id HAVING n>1"):
            pdfs = [dict(x) for x in self._conn.execute(
                "SELECT id, path, rel_path, sha256, size, mtime FROM files "
                "WHERE paper_id=? AND kind='pdf' AND COALESCE(managed,0)=0 ORDER BY id", (r["id"],))]
            if len({p["sha256"] for p in pdfs}) < 2:
                continue  # identical copies - covered by same-sha groups

            def primary_key(p):
                canonical = p["rel_path"] == "paper.pdf"
                return (0 if canonical else 1, -p["size"])

            primary = min(pdfs, key=primary_key)
            out.append({"paper_id": r["id"], "folder": r["folder"],
                        "title": r["title"], "versions": [
                            {"file_id": p["id"], "rel_path": p["rel_path"],
                             "size": p["size"], "mtime": p["mtime"],
                             "sha256": p["sha256"][:12],
                             "suggested_primary": p["id"] == primary["id"]}
                            for p in pdfs],
                        "suggestion": "建议以 paper.pdf(或最大文件)为正本,"
                                      "其余可标 duplicate(不删文件)"})
        return out

    def _paper_detail(self, paper_id: int) -> dict:
        row = self.paper_row(paper_id)
        d = dict(row)
        d["authors"] = [r["name"] for r in self._conn.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))]
        d["tags"] = [r["name"] for r in self._conn.execute(
            "SELECT t.name FROM paper_tags pt JOIN tags t ON t.id=pt.tag_id "
            "WHERE pt.paper_id=? ORDER BY t.name", (paper_id,))]
        if isinstance(d.get("keywords"), str):
            try:
                d["keywords"] = json.loads(d["keywords"])
            except json.JSONDecodeError:
                d["keywords"] = []
        return d
