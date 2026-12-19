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
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def _locked(fn):
    """Serialize one Database method on the shared connection (RLock, reentrant)."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return fn(self, *args, **kwargs)
    return wrapper


SCHEMA_VERSION = 1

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


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # timeout=30: wait out concurrent writers (a busy smb moment or a
        # maintenance script) instead of blowing up the caller after 5s
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False,
                                     timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys=ON")
        # WAL needs shared-memory (-shm) locking, which SMB/network shares do
        # not honor: writes then hang or corrupt ("database disk image is
        # malformed", seen live on \\host\share). WAL only on local drives;
        # network drives stay on the default rollback journal.
        if not _is_network_path(self.path):
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        # migration: older papers_fts lacked the journal column (thesis-type
        # values like "硕士学位论文" must be searchable). FTS5 cannot ALTER,
        # so drop+recreate+reindex; md-body terms return on the next re-import.
        try:
            self._conn.execute("SELECT journal FROM papers_fts LIMIT 1").fetchone()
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
        n_papers = self._conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        n_fts3 = self._conn.execute("SELECT COUNT(*) FROM papers_fts3").fetchone()[0]
        if n_papers and not n_fts3:
            for pid in [r[0] for r in self._conn.execute(
                    "SELECT id FROM papers")]:
                self.reindex_fts(pid)
        # phase-5: lossless migration - files.managed flag for the
        # managed-copy library (0 = original path only, 1 = copy exists
        # under data/library/{folder}/)
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(files)")}
        if "managed" not in cols:
            self._conn.execute(
                "ALTER TABLE files ADD COLUMN managed INTEGER NOT NULL DEFAULT 0")
        # phase-6: papers.kind (article default; values validated on write)
        pcols = {r[1] for r in self._conn.execute("PRAGMA table_info(papers)")}
        if "kind" not in pcols:
            self._conn.execute(
                "ALTER TABLE papers ADD COLUMN kind TEXT NOT NULL "
                "DEFAULT 'article'")
        self._conn.commit()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    @_locked
    def close(self) -> None:
        self._conn.close()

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
                return int(row["id"]), False
            ts = now()
            cur = c.execute(
                "INSERT INTO papers(import_root, folder, created_at, updated_at) "
                "VALUES(?,?,?,?)",
                (import_root, folder, ts, ts),
            )
            return int(cur.lastrowid), True

    def _clear_field(self, c: sqlite3.Connection, paper_id: int, field: str) -> None:
        if field == "authors":
            c.execute("DELETE FROM paper_authors WHERE paper_id=?", (paper_id,))
        elif field == "keywords":
            c.execute("UPDATE papers SET keywords='[]' WHERE id=?", (paper_id,))
        elif field == "doi":
            c.execute("UPDATE papers SET doi=NULL, doi_normalized=NULL WHERE id=?",
                      (paper_id,))
        else:
            c.execute(f"UPDATE papers SET {field}=NULL WHERE id=?", (paper_id,))
        c.execute(
            "INSERT INTO metadata_provenance(paper_id, field, value, source, confidence, updated_at) "
            "VALUES(?,?,NULL,'manual',1.0,?) "
            "ON CONFLICT(paper_id, field) DO UPDATE SET value=NULL, source='manual', "
            "confidence=1.0, updated_at=excluded.updated_at",
            (paper_id, field, now()))

    def set_field(self, paper_id: int, field: str, value: Any,
                  source: str, confidence: float) -> bool:
        """Write a metadata field with provenance.

        Refuses to overwrite a value from a strictly more trustworthy source
        (manual=1.0 is never replaced; equal sources update in place).
        An EMPTY value from source 'manual' is an explicit clear request:
        the column is nulled and the provenance records the manual clear.
        Returns True when the stored value changed.
        """
        if field not in PROVENANCE_FIELDS:
            raise ValueError(f"field {field!r} is not provenance-managed")
        if value in (None, "", []):
            if source != "manual":
                return False  # automatic sources never clear data
            with self.tx() as c:
                self._clear_field(c, paper_id, field)
                c.execute("UPDATE papers SET updated_at=? WHERE id=?", (now(), paper_id))
            return True
        stored = json.dumps(value, ensure_ascii=False) if isinstance(value, list) else str(value)
        with self.tx() as c:
            cur_row = c.execute(
                "SELECT value, source, confidence FROM metadata_provenance WHERE paper_id=? AND field=?",
                (paper_id, field),
            ).fetchone()
            if cur_row:
                if cur_row["source"] == "manual" and source != "manual":
                    return False
                # a strictly more confident source already stored a different
                # value: refuse the downgrade regardless of which source asks
                if (float(cur_row["confidence"]) > confidence
                        and cur_row["value"] != stored):
                    # ONE exception: extending an author list is not a
                    # downgrade. Scopus' dc:creator carries only the FIRST
                    # author, yet it is written at 0.95 (elsevier), which
                    # blocked every later Crossref completion - 478 of 592
                    # library papers were stuck with one author (2026-11-10).
                    if not (field == "authors"
                            and self._author_list_extends(cur_row["value"],
                                                          value)):
                        return False
            c.execute(
                "INSERT INTO metadata_provenance(paper_id, field, value, source, confidence, updated_at) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(paper_id, field) DO UPDATE SET "
                "value=excluded.value, source=excluded.source, "
                "confidence=excluded.confidence, updated_at=excluded.updated_at "
                "WHERE NOT (metadata_provenance.source='manual' AND excluded.source!='manual')",
                (paper_id, field, stored, source, confidence, now()),
            )
            col = "doi_normalized" if field == "doi" else field
            if field == "authors":
                self._set_authors(c, paper_id, value)
            elif field == "keywords":
                c.execute("UPDATE papers SET keywords=? WHERE id=?", (stored, paper_id))
            elif field == "doi":
                c.execute("UPDATE papers SET doi=?, doi_normalized=? WHERE id=?",
                          (stored, normalize_doi(stored), paper_id))
            else:
                c.execute(f"UPDATE papers SET {col}=? WHERE id=?", (stored, paper_id))
            c.execute("UPDATE papers SET updated_at=? WHERE id=?", (now(), paper_id))
            return True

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
        """Index one file. Returns True when a new row was created."""
        with self.tx() as c:
            row = c.execute(
                "SELECT id, sha256, size, mtime FROM files WHERE paper_id=? AND kind=? AND rel_path=?",
                (paper_id, kind, rel_path),
            ).fetchone()
            ts = now()
            if row:
                c.execute(
                    "UPDATE files SET path=?, sha256=?, size=?, mtime=?, status='indexed' WHERE id=?",
                    (str(path), sha256, size, mtime, row["id"]),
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

    def reindex_fts(self, paper_id: int, md_body: str = "") -> None:
        with self.tx() as c:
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

    @_locked
    def search_substring(self, query: str) -> list[int]:
        """Trigram substring search (Chinese 子串 included). Requires >=3
        characters; shorter queries honestly return no hits."""
        q = (query or "").strip()
        if len(q) < 3:
            return []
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
        if query.strip():
            ids = (self.search_substring(query) if mode == "substring"
                   else self.search(query))
            if not ids:
                return []
            sql.append(f"AND p.id IN ({','.join('?' * len(ids))})")
            args.extend(ids)
        order = {"updated_desc": "p.updated_at DESC", "year_desc": "p.year DESC",
                 "year_asc": "p.year ASC", "title_asc": "p.title ASC"}.get(sort, "p.updated_at DESC")
        sql.append(f"ORDER BY {order}")
        rows = self._conn.execute(" ".join(sql), args).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["authors"] = [x["name"] for x in self._conn.execute(
                "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
                "WHERE pa.paper_id=? ORDER BY pa.position", (d["id"],))]
            d["tags"] = [x["name"] for x in self._conn.execute(
                "SELECT t.name FROM paper_tags pt JOIN tags t ON t.id=pt.tag_id "
                "WHERE pt.paper_id=? ORDER BY t.name", (d["id"],))]
            out.append(d)
        return out

    @_locked
    def provenance(self, paper_id: int) -> list[dict[str, Any]]:
        return [dict(r) for r in self._conn.execute(
            "SELECT field, value, source, confidence, updated_at FROM metadata_provenance "
            "WHERE paper_id=? ORDER BY field", (paper_id,))]

    def add_tag(self, paper_id: int, name: str) -> None:
        name = name.strip()
        if not name:
            return
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO tags(name) VALUES(?)", (name,))
            tid = c.execute("SELECT id FROM tags WHERE name=?", (name,)).fetchone()["id"]
            c.execute("INSERT OR IGNORE INTO paper_tags(paper_id, tag_id) VALUES(?,?)",
                      (paper_id, tid))

    def remove_tag(self, paper_id: int, name: str) -> None:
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

    def create_job(self, kind: str, paper_id: int | None, status: str, detail: str) -> int:
        with self.tx() as c:
            ts = now()
            cur = c.execute(
                "INSERT INTO jobs(kind, paper_id, status, detail, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?)", (kind, paper_id, status, detail, ts, ts))
            return int(cur.lastrowid)

    # ---------------- phase-5: groups (NE-style) ------------------------------

    def create_group(self, name: str, kind: str = "manual",
                     criteria: dict | None = None) -> int:
        if kind not in ("manual", "smart", "search"):
            raise ValueError("kind must be manual|smart|search")
        if kind == "smart" and not isinstance(criteria, dict) or \
                (kind == "smart" and criteria.get("by") not in
                 ("year", "journal", "tag", "has_pdf", "has_md", "kind")):
            raise ValueError("smart group needs criteria.by in "
                             "year|journal|tag|has_pdf|has_md|kind")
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

    def smart_matches(self, criteria: dict) -> list[int]:
        by, val = criteria.get("by"), criteria.get("value")
        rows = self.list_papers(sort="title_asc")
        if by == "year":
            return [r["id"] for r in rows if r.get("year") == val]
        if by == "journal":
            v = str(val or "").strip().lower()
            return [r["id"] for r in rows
                    if v and (r.get("journal") or "").lower() == v]
        if by == "tag":
            return [r["id"] for r in rows if val in (r.get("tags") or [])]
        if by == "has_pdf":
            want = bool(val)
            return [r["id"] for r in rows
                    if (r["pdf_status"] == "available") == want]
        if by == "has_md":
            want = bool(val)
            return [r["id"] for r in rows
                    if (r["md_status"] == "available") == want]
        if by == "kind":
            return [r["id"] for r in rows if r.get("kind") == val]
        return []

    @_locked
    def list_groups(self) -> list[dict]:
        out = []
        for r in self._conn.execute("SELECT * FROM groups ORDER BY kind, name"):
            g = dict(r)
            if g["kind"] == "smart":
                try:
                    crit = json.loads(g["criteria"] or "{}")
                except json.JSONDecodeError:
                    crit = {}
                g["criteria"] = crit
                g["count"] = len(self.smart_matches(crit))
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

    @_locked
    def group_paper_ids(self, group_id: int) -> list[int]:
        g = self.group_row(group_id)
        if not g:
            return []
        if g["kind"] == "smart":
            try:
                return self.smart_matches(json.loads(g["criteria"] or "{}"))
            except json.JSONDecodeError:
                return []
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
        with self.tx() as c:
            cur = c.execute("UPDATE files SET managed=? WHERE id=?",
                            (1 if managed else 0, file_id))
            return cur.rowcount > 0

    @_locked
    def file_sha_exists(self, sha: str, kind: str = "pdf") -> bool:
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
        with self.tx() as c:
            cur = c.execute("UPDATE files SET status=? WHERE id=?", (status, file_id))
            return cur.rowcount > 0

    def merge_papers(self, keep_id: int, drop_id: int) -> dict:
        """Merge drop INTO keep: move files (dedup by sha), fill only EMPTY
        metadata fields (never overwrite), union tags, append notes, delete
        the drop row. Everything is snapshotted into merge_log so the merge
        can be fully undone. Original files on disk are never touched."""
        if keep_id == drop_id:
            raise ValueError("cannot merge a paper into itself")
        keep, drop = self.paper_row(keep_id), self.paper_row(drop_id)
        if not keep or not drop:
            raise KeyError("paper not found")

        # ---- full snapshot BEFORE any change (for undo) --------------------
        drop_full = self._paper_detail(drop_id)
        keep_full = self._paper_detail(keep_id)
        snap = {
            "drop": {"row": dict(drop),
                     "provenance": self.provenance(drop_id),
                     "authors": drop_full["authors"],
                     "tags": drop_full["tags"],
                     "files": [dict(r) for r in self._conn.execute(
                         "SELECT * FROM files WHERE paper_id=?", (drop_id,))]},
            "keep": {"notes_before": keep.get("notes") or "",
                     "tags_before": list(keep_full["tags"]),
                     "filled_fields": [],
                     "moved_file_ids": []},
        }

        moved, skipped_same_sha, renamed = 0, 0, []
        with self.tx() as c:
            existing = {(r["kind"], r["rel_path"]): r["sha256"]
                        for r in c.execute(
                            "SELECT kind, rel_path, sha256 FROM files "
                            "WHERE paper_id=?", (keep_id,))}
            keep_shas = {r["sha256"] for r in c.execute(
                "SELECT sha256 FROM files WHERE paper_id=?", (keep_id,))}
            for f in c.execute("SELECT * FROM files WHERE paper_id=? "
                               "ORDER BY id", (drop_id,)).fetchall():
                if f["sha256"] in keep_shas:
                    skipped_same_sha += 1
                    continue
                rel, kind = f["rel_path"], f["kind"]
                n = 2
                while (kind, rel) in existing:
                    suffix = Path(rel).suffix
                    rel = f"{Path(rel).with_suffix('')}.{n}{suffix}"
                    n += 1
                if rel != f["rel_path"]:
                    renamed.append((f["rel_path"], rel))
                cur = c.execute(
                    "INSERT INTO files(paper_id, kind, path, rel_path, sha256, "
                    "size, mtime, status, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (keep_id, kind, f["path"], rel, f["sha256"], f["size"],
                     f["mtime"], f["status"], now()))
                snap["keep"]["moved_file_ids"].append(int(cur.lastrowid))
                existing[(kind, rel)] = f["sha256"]
                keep_shas.add(f["sha256"])
                moved += 1
        # fill only empty metadata fields from the dropped paper
        filled = []
        for field in ("title", "year", "journal", "volume", "issue", "pages",
                      "doi", "abstract"):
            if keep.get(field) in (None, "") and drop_full.get(field) not in (None, ""):
                if self.set_field(keep_id, field, drop_full[field], "merge", 0.5):
                    filled.append(field)
        if not keep.get("authors") and drop_full.get("authors"):
            self.set_field(keep_id, "authors", drop_full["authors"], "merge", 0.5)
            filled.append("authors")
        snap["keep"]["filled_fields"] = filled
        # union tags
        for t in drop_full.get("tags", []):
            self.add_tag(keep_id, t)
        # append notes
        if (drop_full.get("notes") or "").strip():
            merged_notes = ((keep.get("notes") or "") +
                            ("\n" if keep.get("notes") else "") +
                            f"[merged from {drop['folder']}] " + drop_full["notes"])
            with self.tx() as c:
                c.execute("UPDATE papers SET notes=? WHERE id=?",
                          (merged_notes, keep_id))
        with self.tx() as c:
            c.execute("DELETE FROM papers WHERE id=?", (drop_id,))
            c.execute("INSERT INTO merge_log(keep_id, drop_id, kept_folder, "
                      "dropped_folder, snapshot, created_at) VALUES(?,?,?,?,?,?)",
                      (keep_id, drop_id, keep["folder"], drop["folder"],
                       json.dumps(snap, ensure_ascii=False, default=str), now()))
        self._conn.execute("DELETE FROM papers_fts WHERE papers_id=?", (drop_id,))
        self._conn.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (drop_id,))
        self._conn.commit()
        # refresh asset statuses from the merged file set
        has_pdf = self._conn.execute(
            "SELECT 1 FROM files WHERE paper_id=? AND kind='pdf' LIMIT 1",
            (keep_id,)).fetchone()
        has_md = self._conn.execute(
            "SELECT 1 FROM files WHERE paper_id=? AND kind='md' LIMIT 1",
            (keep_id,)).fetchone()
        self.set_status(keep_id,
                        pdf_status="available" if has_pdf else "missing",
                        md_status="available" if has_md else "missing")
        self.reindex_fts(keep_id)
        merge_row = self._conn.execute(
            "SELECT id FROM merge_log ORDER BY id DESC LIMIT 1").fetchone()
        merge_id = int(merge_row["id"])
        self.create_job("merge", keep_id, "done",
                        f"kept={keep['folder']}; dropped={drop['folder']}; "
                        f"moved={moved} skipped_same_sha={skipped_same_sha} "
                        f"filled={filled}; merge_log#{merge_id}")
        return {"kept": keep["folder"], "dropped": drop["folder"],
                "files_moved": moved, "files_skipped_same_sha": skipped_same_sha,
                "relpath_renamed": renamed, "fields_filled": filled,
                "merge_log_id": merge_id}

    def undo_merge(self, merge_log_id: int) -> dict:
        """Fully roll back a merge: the dropped paper returns as an
        independent record (row + provenance + authors + tags + files) and
        every change made to the keeper is reverted. Disk untouched."""
        row = self._conn.execute("SELECT * FROM merge_log WHERE id=?",
                                 (merge_log_id,)).fetchone()
        if not row:
            raise KeyError(f"merge_log {merge_log_id} not found")
        if row["undone"]:
            raise ValueError(f"merge_log {merge_log_id} already undone")
        snap = json.loads(row["snapshot"])
        keep_id = int(row["keep_id"])
        d = snap["drop"]

        # 1) revert keeper: moved files out, merge-filled fields cleared,
        #    added tags removed, notes restored
        with self.tx() as c:
            for fid in snap["keep"]["moved_file_ids"]:
                c.execute("DELETE FROM files WHERE id=?", (fid,))
            for field in snap["keep"]["filled_fields"]:
                cur = c.execute(
                    "SELECT source FROM metadata_provenance "
                    "WHERE paper_id=? AND field=?", (keep_id, field)).fetchone()
                if cur and cur["source"] == "merge":  # untouched since merge
                    c.execute("DELETE FROM metadata_provenance "
                              "WHERE paper_id=? AND field=?", (keep_id, field))
                    col = "doi_normalized" if field == "doi" else field
                    if field == "authors":
                        c.execute("DELETE FROM paper_authors WHERE paper_id=?",
                                  (keep_id,))
                    elif field == "keywords":
                        c.execute("UPDATE papers SET keywords='[]' WHERE id=?",
                                  (keep_id,))
                    elif field == "doi":
                        c.execute("UPDATE papers SET doi=NULL, doi_normalized=NULL "
                                  "WHERE id=?", (keep_id,))
                    else:
                        c.execute(f"UPDATE papers SET {col}=NULL WHERE id=?",
                                  (keep_id,))
        for t in snap["drop"]["tags"]:
            if t not in snap["keep"]["tags_before"]:
                self.remove_tag(keep_id, t)
        with self.tx() as c:
            c.execute("UPDATE papers SET notes=? WHERE id=?",
                      (snap["keep"]["notes_before"], keep_id))
            c.execute("UPDATE merge_log SET undone=1 WHERE id=?", (merge_log_id,))

        # 2) recreate the dropped paper as an independent record
        old = d["row"]
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO papers(import_root, folder, title, year, journal, "
                "volume, issue, pages, doi, doi_normalized, abstract, keywords, "
                "notes, pdf_status, md_status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (old["import_root"], old["folder"], old["title"], old["year"],
                 old["journal"], old["volume"], old["issue"], old["pages"],
                 old["doi"], old["doi_normalized"], old["abstract"],
                 old["keywords"], old["notes"], old["pdf_status"],
                 old["md_status"], now(), now()))
            new_id = int(cur.lastrowid)
            for p in d["provenance"]:
                c.execute("INSERT OR IGNORE INTO metadata_provenance("
                          "paper_id, field, value, source, confidence, updated_at) "
                          "VALUES(?,?,?,?,?,?)",
                          (new_id, p["field"], p["value"], p["source"],
                           p["confidence"], now()))
            for pos, name in enumerate(d["authors"]):
                c.execute("INSERT OR IGNORE INTO authors(name) VALUES(?)", (name,))
                aid = c.execute("SELECT id FROM authors WHERE name=?",
                                (name,)).fetchone()["id"]
                c.execute("INSERT OR IGNORE INTO paper_authors(paper_id, author_id,"
                          " position) VALUES(?,?,?)", (new_id, aid, pos))
            for f in d["files"]:
                c.execute("INSERT INTO files(paper_id, kind, path, rel_path, "
                          "sha256, size, mtime, status, created_at) "
                          "VALUES(?,?,?,?,?,?,?,?,?)",
                          (new_id, f["kind"], f["path"], f["rel_path"],
                           f["sha256"], f["size"], f["mtime"], "indexed", now()))
        for t in d["tags"]:
            self.add_tag(new_id, t)
        # 3) keeper statuses + both FTS rows
        has_pdf = self._conn.execute(
            "SELECT 1 FROM files WHERE paper_id=? AND kind='pdf' LIMIT 1",
            (keep_id,)).fetchone()
        has_md = self._conn.execute(
            "SELECT 1 FROM files WHERE paper_id=? AND kind='md' LIMIT 1",
            (keep_id,)).fetchone()
        self.set_status(keep_id,
                        pdf_status="available" if has_pdf else "missing",
                        md_status="available" if has_md else "missing")
        self.reindex_fts(keep_id)
        self.reindex_fts(new_id)
        self.create_job("merge_undo", new_id, "done",
                        f"restored {old['folder']} (new id {new_id}); "
                        f"merge_log#{merge_log_id} reverted")
        return {"restored_paper_id": new_id, "restored_folder": old["folder"],
                "kept_paper_id": keep_id, "merge_log_id": merge_log_id}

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
        """Restore every 'duplicate' file row to 'indexed' (undo auto-mark)."""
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
