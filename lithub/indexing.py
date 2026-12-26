"""Index state machine for schema v2 (2.0-a.2).

Two durable, independent index surfaces exist:

* ``asset_index_state`` - one row per asset.  It is written **only** by the
  asset indexing / validation flows in this module (and by the explicit v1 ->
  v2 migration).  ``state='indexed'`` is only valid when ``indexed_sha256``
  equals ``assets.sha256`` and the bytes on disk were verified against it.
* ``paper_index_status`` - one row per paper with separate
  ``metadata_status`` and ``body_status`` plus diagnostics and the digest of
  the active body sources.  There is deliberately no ``paper_texts.body``
  copy: the Markdown assets stay the single source of truth.

Rules implemented here:

* metadata refreshes only rewrite the metadata columns of ``papers_fts``/
  ``papers_fts3`` and never touch the stored body or ``body_status``;
* only Markdown assets/links/roles/``search_enabled``/asset state changes mark
  ``body_status`` stale; the old FTS body is kept until a rebuild succeeds;
* a body rebuild consumes only ``asset_index_state='indexed'`` assets, verifies
  their bytes on read, atomically replaces the FTS rows on success, and on
  failure preserves the previous body and records ``error``/``stale``;
* a paper rebuild never writes ``asset_index_state``; when an indexed asset
  fails verification it records the paper error and reports the asset as a
  validation trigger (the caller runs the asset validation flow);
* an asset state change fans out to every linked paper with an active
  ``search_enabled=1`` Markdown link: mark them stale, then rebuild each paper
  in its own transaction so one failing paper never blocks another.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import pathnorm

ASSET_INDEX_STATES = ("pending", "indexed", "stale", "missing", "error")
METADATA_STATUSES = ("indexed", "stale", "error")
BODY_STATUSES = ("missing", "pending", "stale", "indexed", "partial", "error")
FTS_MD_LIMIT = 400_000
FTS_METADATA_FIELDS = frozenset(
    {"title", "journal", "abstract", "authors", "keywords", "notes"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _io_path(path: Path | str) -> Path:
    p = Path(str(path))
    if str(p).startswith("\\\\?\\"):
        return p
    if len(str(p)) > pathnorm.LONG_THRESHOLD:
        return Path(pathnorm.add_long_prefix(str(p)))
    return p


def infer_db_root(db_path: Path | str) -> Path:
    p = Path(db_path)
    if p.parent.name.lower() == "data":
        return p.parent.parent
    return p.parent


def _has_table(c: sqlite3.Connection, name: str) -> bool:
    try:
        return bool(c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,)).fetchone())
    except sqlite3.DatabaseError:
        return False


def _combine_errors(metadata_error: str, body_error: str) -> str:
    parts = [p for p in (metadata_error or "", body_error or "") if p]
    return "; ".join(parts)[:1000]


def derive_paper_index_status(metadata_status: str, body_status: str) -> str:
    """Read-only derived summary over the two independent paper statuses."""
    if metadata_status == "error" or body_status == "error":
        return "error"
    if metadata_status in ("stale",) or body_status in ("stale", "pending"):
        return "stale"
    if body_status == "missing":
        return "missing"
    if body_status == "partial":
        return "partial"
    if metadata_status == "indexed" and body_status == "indexed":
        return "indexed"
    return "stale"


# --------------------------------------------------------------- paper status

def ensure_paper_index_row(c: sqlite3.Connection, paper_id: int,
                           *, ts: str | None = None) -> None:
    if not _has_table(c, "paper_index_status"):
        return
    row = c.execute("SELECT 1 FROM paper_index_status WHERE paper_id=?",
                    (int(paper_id),)).fetchone()
    if row:
        return
    if not c.execute("SELECT 1 FROM papers WHERE id=?", (int(paper_id),)).fetchone():
        return
    t = ts or _now()
    c.execute(
        "INSERT INTO paper_index_status(paper_id, metadata_status, body_status, "
        "body_sha256, body_source_key, updated_at) "
        "VALUES(?, 'stale', 'missing', ?, ?, ?)",
        (int(paper_id), _sha256_text(""), source_key_from_entries([]), t))


def _paper_status_row(c: sqlite3.Connection,
                      paper_id: int) -> sqlite3.Row | None:
    if not _has_table(c, "paper_index_status"):
        return None
    return c.execute("SELECT * FROM paper_index_status WHERE paper_id=?",
                     (int(paper_id),)).fetchone()


def mark_metadata_stale_in_tx(c: sqlite3.Connection, paper_id: int) -> bool:
    """Flag a paper's metadata as needing reindex (same transaction)."""
    if not _has_table(c, "paper_index_status"):
        return False
    ensure_paper_index_row(c, paper_id)
    row = _paper_status_row(c, paper_id)
    if not row:
        return False
    ts = _now()
    last = _combine_errors("", row["body_error"] or "")
    if (row["metadata_status"] == "stale" and row["metadata_error"] == ""
            and (row["last_error"] or "") == last):
        return False
    c.execute(
        "UPDATE paper_index_status SET metadata_status='stale', "
        "metadata_error='', last_error=?, updated_at=? WHERE paper_id=?",
        (last, ts, int(paper_id)))
    return True


def mark_body_stale_in_tx(c: sqlite3.Connection, paper_id: int,
                          reason: str = "") -> bool:
    """Flag a paper's body as needing a rebuild (never touches FTS)."""
    if not _has_table(c, "paper_index_status"):
        return False
    ensure_paper_index_row(c, paper_id)
    row = _paper_status_row(c, paper_id)
    if not row:
        return False
    ts = _now()
    # body_error is kept for diagnostics only while rebuilding; stale clears it.
    last = _combine_errors(row["metadata_error"] or "", "")
    if (row["body_status"] == "stale" and row["body_error"] == ""
            and (row["last_error"] or "") == last):
        return False
    c.execute(
        "UPDATE paper_index_status SET body_status='stale', body_error='', "
        "last_error=?, updated_at=? WHERE paper_id=?",
        (last, ts, int(paper_id)))
    return True


def set_metadata_status_in_tx(c: sqlite3.Connection, paper_id: int,
                              status: str, error: str = "") -> bool:
    if status not in METADATA_STATUSES:
        raise ValueError(f"invalid metadata_status {status!r}")
    if not _has_table(c, "paper_index_status"):
        return False
    ensure_paper_index_row(c, paper_id)
    row = _paper_status_row(c, paper_id)
    if not row:
        return False
    error = (error or "")[:1000]
    last = _combine_errors(error, row["body_error"] or "")
    ts = _now()
    changed = False
    if (row["metadata_status"] != status or
            (row["metadata_error"] or "") != error or
            (row["last_error"] or "") != last):
        changed = True
    if not changed:
        return False
    if status == "indexed":
        c.execute(
            "UPDATE paper_index_status SET metadata_status=?, metadata_error=?, "
            "metadata_updated_at=?, last_error=?, updated_at=? WHERE paper_id=?",
            (status, error, ts, last, ts, int(paper_id)))
    else:
        c.execute(
            "UPDATE paper_index_status SET metadata_status=?, metadata_error=?, "
            "last_error=?, updated_at=? WHERE paper_id=?",
            (status, error, last, ts, int(paper_id)))
    return True


def _set_body_fields_in_tx(
        c: sqlite3.Connection, paper_id: int, *, status: str, error: str = "",
        source_key: str | None = None, body_sha256: str | None = None,
        body_chars: int | None = None, stamp_indexed: bool = False) -> bool:
    if status not in BODY_STATUSES:
        raise ValueError(f"invalid body_status {status!r}")
    if not _has_table(c, "paper_index_status"):
        return False
    ensure_paper_index_row(c, paper_id)
    row = _paper_status_row(c, paper_id)
    if not row:
        return False
    error = (error or "")[:1000]
    last = _combine_errors(row["metadata_error"] or "", error)
    ts = _now()
    updates: list[str] = []
    args: list[Any] = []
    if row["body_status"] != status:
        updates.append("body_status=?"); args.append(status)
    if (row["body_error"] or "") != error:
        updates.append("body_error=?"); args.append(error)
    if (row["last_error"] or "") != last:
        updates.append("last_error=?"); args.append(last)
    if source_key is not None and (row["body_source_key"] or "") != source_key:
        updates.append("body_source_key=?"); args.append(source_key)
    if body_sha256 is not None and (row["body_sha256"] or "") != body_sha256:
        updates.append("body_sha256=?"); args.append(body_sha256)
    if body_chars is not None and int(row["body_chars"] or 0) != int(body_chars):
        updates.append("body_chars=?"); args.append(int(body_chars))
    if not updates:
        return False
    if stamp_indexed:
        updates += ["body_updated_at=?", "updated_at=?"]
        args += [ts, ts]
    else:
        updates.append("updated_at=?"); args.append(ts)
    args.append(int(paper_id))
    c.execute(f"UPDATE paper_index_status SET {', '.join(updates)} "
              f"WHERE paper_id=?", args)
    return True


# ------------------------------------------------------------ FTS row helpers

_FTS_SELECT = ("SELECT papers_id, title, journal, abstract, authors_text, "
               "keywords, notes, md_body FROM papers_fts WHERE papers_id=?")


def metadata_fields(c: sqlite3.Connection, paper_id: int) -> dict[str, str] | None:
    p = c.execute("SELECT * FROM papers WHERE id=?", (int(paper_id),)).fetchone()
    if not p:
        return None
    authors = " ".join(
        r["name"] for r in c.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a "
            "ON a.id=pa.author_id WHERE pa.paper_id=? ORDER BY pa.position",
            (int(paper_id),)))
    return {
        "title": p["title"] or "",
        "journal": p["journal"] or "",
        "abstract": p["abstract"] or "",
        "authors_text": authors,
        "keywords": p["keywords"] or "",
        "notes": p["notes"] or "",
    }


def _current_fts_row(c: sqlite3.Connection, paper_id: int) -> sqlite3.Row | None:
    return c.execute(_FTS_SELECT + " ORDER BY rowid LIMIT 1",
                     (int(paper_id),)).fetchone()


def _current_fts_count(c: sqlite3.Connection, paper_id: int) -> int:
    try:
        return int(c.execute(
            "SELECT COUNT(*) FROM papers_fts WHERE papers_id=?",
            (int(paper_id),)).fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def _current_fts3(c: sqlite3.Connection, paper_id: int) -> tuple[str, int]:
    try:
        rows = c.execute(
            "SELECT body FROM papers_fts3 WHERE papers_id=? ORDER BY rowid",
            (int(paper_id),)).fetchall()
    except sqlite3.OperationalError:
        return "", 0
    if not rows:
        return "", 0
    return (rows[0]["body"] or ""), len(rows)


def _write_fts_rows_in_tx(c: sqlite3.Connection, paper_id: int,
                          metadata: dict[str, str], md_body: str) -> bool:
    """Atomically replace the two FTS rows of a paper (no commit)."""
    md_body = md_body or ""
    changed = False
    fts_count = _current_fts_count(c, paper_id)
    old = _current_fts_row(c, paper_id)
    desired = {**metadata, "md_body": md_body}
    if (fts_count != 1 or old is None or
            any((old[k] or "") != desired.get(k, "")
                for k in ("title", "journal", "abstract", "authors_text",
                          "keywords", "notes", "md_body"))):
        c.execute("DELETE FROM papers_fts WHERE papers_id=?", (int(paper_id),))
        c.execute(
            "INSERT INTO papers_fts(papers_id, title, journal, abstract, "
            "authors_text, keywords, notes, md_body) VALUES(?,?,?,?,?,?,?,?)",
            (int(paper_id), metadata["title"], metadata["journal"],
             metadata["abstract"], metadata["authors_text"],
             metadata["keywords"], metadata["notes"], md_body))
        changed = True
    body = " ".join(filter(None, [
        metadata["title"], metadata["journal"], metadata["abstract"],
        metadata["authors_text"], metadata["keywords"], metadata["notes"],
        md_body]))
    old3_body, old3_count = _current_fts3(c, paper_id)
    if old3_count != 1 or old3_body != body:
        c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (int(paper_id),))
        c.execute("INSERT INTO papers_fts3(papers_id, body) VALUES(?,?)",
                  (int(paper_id), body))
        changed = True
    return changed


def reindex_metadata_in_tx(c: sqlite3.Connection, paper_id: int, *,
                           touch_status: bool = True) -> dict[str, Any]:
    """Refresh FTS metadata only; the stored body and body_status are kept."""
    paper_id = int(paper_id)
    meta = metadata_fields(c, paper_id)
    if meta is None:
        c.execute("DELETE FROM papers_fts WHERE papers_id=?", (paper_id,))
        c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (paper_id,))
        if _has_table(c, "paper_index_status"):
            c.execute("DELETE FROM paper_index_status WHERE paper_id=?",
                      (paper_id,))
        return {"changed": False, "missing": True, "body": ""}
    old = _current_fts_row(c, paper_id)
    md_body = (old["md_body"] or "") if old else ""
    changed = _write_fts_rows_in_tx(c, paper_id, meta, md_body)
    if touch_status:
        changed = set_metadata_status_in_tx(c, paper_id, "indexed") or changed
    return {"changed": changed, "missing": False, "body": md_body,
            "metadata": meta}


# ------------------------------------------------------------- body rebuild

def _source_key(sources: list[dict[str, Any]]) -> str:
    payload = {"v": 1, "limit": FTS_MD_LIMIT, "sources": sources}
    return _sha256_text(canonical_json(payload))


#: Stable descriptor fields used for ``paper_index_status.body_source_key``.
#: Transient read diagnostics (e.g. ``reason``/``consumed``) are deliberately
#: excluded so verification can recompute the expected key from the DB rows.
_SOURCE_KEY_FIELDS = (
    "link_id", "asset_id", "role", "search_enabled", "status", "sha256",
    "index_state", "indexed_sha256",
)


def source_key_from_entries(entries: list[dict[str, Any]]) -> str:
    stable = [{k: e.get(k) for k in _SOURCE_KEY_FIELDS} for e in entries]
    return _source_key(stable)


def _read_asset_bytes(path: Path) -> bytes:
    with _io_path(path).open("rb") as f:
        return f.read()


def rebuild_body_in_tx(store, c: sqlite3.Connection,
                       paper_id: int) -> dict[str, Any]:
    """Recompute the FTS body of one paper from its active Markdown links.

    The FTS rows are replaced atomically only when the result is usable
    (``indexed``/``partial``/``missing``).  On failure the previous rows stay
    untouched and only the status diagnostics change.  Never writes
    ``asset_index_state``; assets that fail verification are returned in
    ``triggers`` for the caller to validate through the asset flow.
    """
    paper_id = int(paper_id)
    if not c.execute("SELECT 1 FROM papers WHERE id=?", (paper_id,)).fetchone():
        c.execute("DELETE FROM papers_fts WHERE papers_id=?", (paper_id,))
        c.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (paper_id,))
        if _has_table(c, "paper_index_status"):
            c.execute("DELETE FROM paper_index_status WHERE paper_id=?",
                      (paper_id,))
        return {"changed": False, "missing": True, "status": "missing",
                "body": "", "body_chars": 0, "sources": [], "triggers": [],
                "unavailable": []}
    ensure_paper_index_row(c, paper_id)
    rows = c.execute(
        "SELECT pa.link_id, pa.asset_id, pa.role, pa.search_enabled, "
        "pa.status AS link_status, pa.rel_path, a.kind, a.sha256, a.size, "
        "a.storage_rel, a.origin_path, a.status AS asset_status, "
        "ais.state AS index_state, ais.indexed_sha256 AS indexed_sha256 "
        "FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
        "LEFT JOIN asset_index_state ais ON ais.asset_id=pa.asset_id "
        "WHERE pa.paper_id=? AND a.kind='md' AND pa.search_enabled=1 "
        "AND pa.status<>'superseded' "
        "ORDER BY CASE pa.role WHEN 'primary' THEN 0 ELSE 1 END, pa.link_id",
        (paper_id,)).fetchall()
    ts = _now()

    def _finish_error(status: str, error: str, triggers: list[str],
                      sources: list[dict[str, Any]],
                      unavailable: list[dict[str, Any]]) -> dict[str, Any]:
        current = _current_fts_row(c, paper_id)
        old_body = (current["md_body"] or "") if current else ""
        changed = _set_body_fields_in_tx(
            c, paper_id, status=status, error=error)
        return {"changed": changed, "missing": False, "status": status,
                "body": old_body, "body_chars": len(old_body),
                "sources": sources,
                "triggers": list(dict.fromkeys(triggers)),
                "unavailable": unavailable}

    if not rows:
        meta = metadata_fields(c, paper_id) or {}
        changed = _write_fts_rows_in_tx(c, paper_id, meta, "")
        empty_key = _source_key([])
        changed = _set_body_fields_in_tx(
            c, paper_id, status="missing", error="", source_key=empty_key,
            body_sha256=_sha256_text(""), body_chars=0, stamp_indexed=True
        ) or changed
        return {"changed": changed, "missing": False, "status": "missing",
                "body": "", "body_chars": 0, "sources": [], "triggers": [],
                "unavailable": []}

    consumed_texts: list[str] = []
    sources: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []
    triggers: list[str] = []
    fatal_read_failure = False
    pending_states: list[str] = []

    for s in rows:
        aid = str(s["asset_id"])
        entry: dict[str, Any] = {
            "link_id": int(s["link_id"]), "asset_id": aid,
            "role": s["role"], "search_enabled": int(s["search_enabled"] or 0),
            "status": s["link_status"], "sha256": s["sha256"],
            "index_state": s["index_state"],
            "indexed_sha256": s["indexed_sha256"], "consumed": False,
        }
        sources.append(entry)
        reason = None
        fatal = False
        if s["asset_status"] != "available":
            reason = f"asset status is {s['asset_status']}"
            if s["index_state"] == "indexed":
                fatal = True
                triggers.append(aid)
        elif s["index_state"] != "indexed":
            state = s["index_state"] or "missing"
            reason = f"asset index state is {state}"
            pending_states.append(state)
        elif (s["indexed_sha256"] or "") != (s["sha256"] or ""):
            reason = "asset indexed_sha256 does not match asset sha256"
            fatal = True
            triggers.append(aid)
        else:
            path = None
            try:
                path = store.resolve_asset_path(dict(s))
            except Exception:
                path = None
            if not path:
                reason = "asset file is missing"
                fatal = True
                triggers.append(aid)
            else:
                try:
                    data = _read_asset_bytes(path)
                    if (len(data) != int(s["size"]) or
                            _sha256_bytes(data) != str(s["sha256"])):
                        reason = "asset file size/sha256 mismatch"
                        fatal = True
                        triggers.append(aid)
                    else:
                        text = data.decode("utf-8", errors="replace")
                        consumed_texts.append(text)
                        entry["consumed"] = True
                except OSError as e:
                    reason = f"asset file unreadable: {e}"
                    fatal = True
                    triggers.append(aid)
        if reason:
            if fatal:
                fatal_read_failure = True
            unavailable.append({"link_id": int(s["link_id"]),
                                "asset_id": aid, "reason": reason,
                                "fatal": fatal})
            entry["reason"] = reason

    if fatal_read_failure:
        err = "; ".join(f"{u['asset_id']}: {u['reason']}"
                        for u in unavailable if u["fatal"])
        return _finish_error("error", err[:1000], triggers, sources, unavailable)

    if not consumed_texts:
        # Active searchable Markdown links exist but none is usable yet.
        err = "; ".join(f"{u['asset_id']}: {u['reason']}" for u in unavailable)
        if pending_states and all(st in ("pending", "stale", "missing", None)
                                  for st in pending_states) and \
                all("asset index state" in u["reason"] for u in unavailable):
            status = "pending" if all(st == "pending" for st in pending_states) \
                else "stale"
        else:
            status = "error"
        return _finish_error(status, err[:1000], triggers, sources, unavailable)

    body = "\n".join(consumed_texts)[:FTS_MD_LIMIT]
    if len(consumed_texts) == len(rows):
        status = "indexed"
        err = ""
    else:
        status = "partial"
        err = "; ".join(f"{u['asset_id']}: {u['reason']}" for u in unavailable)
    meta = metadata_fields(c, paper_id) or {}
    fts_changed = _write_fts_rows_in_tx(c, paper_id, meta, body)
    source_key = source_key_from_entries(sources)
    status_changed = _set_body_fields_in_tx(
        c, paper_id, status=status, error=err[:1000], source_key=source_key,
        body_sha256=_sha256_text(body), body_chars=len(body),
        stamp_indexed=True)
    return {"changed": bool(fts_changed or status_changed), "missing": False,
            "status": status, "body": body, "body_chars": len(body),
            "body_sha256": _sha256_text(body), "source_key": source_key,
            "sources": sources, "triggers": list(dict.fromkeys(triggers)),
            "unavailable": unavailable}


# --------------------------------------------------------- asset validation

def _get_asset_path(store, asset_row: dict) -> Path | None:
    try:
        return store.resolve_asset_path(asset_row)
    except Exception:
        return None


def init_asset_index_state_in_tx(
        c: sqlite3.Connection, asset_id: str, *, kind: str, status: str,
        sha256: str, verified: bool = True, body_chars: int = 0,
        body_sha256: str = "", ts: str | None = None) -> None:
    """Create the asset_index_state row for a newly inserted asset.

    ``verified`` records that the caller has just computed/verified the bytes
    (written through AssetStore or checked by migration shadow validation).
    """
    if not _has_table(c, "asset_index_state"):
        return
    t = ts or _now()
    if status == "missing":
        state, indexed_sha = "missing", None
    elif status == "error":
        state, indexed_sha = "error", None
    elif verified:
        state, indexed_sha = "indexed", sha256
    else:
        state, indexed_sha = "pending", None
    c.execute(
        "INSERT INTO asset_index_state(asset_id, state, indexed_sha256, "
        "indexed_at, body_sha256, body_chars, error, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(asset_id) DO UPDATE SET "
        "state=excluded.state, indexed_sha256=excluded.indexed_sha256, "
        "indexed_at=excluded.indexed_at, body_sha256=excluded.body_sha256, "
        "body_chars=excluded.body_chars, error=excluded.error, "
        "updated_at=excluded.updated_at",
        (asset_id, state, indexed_sha, t if state == "indexed" else None,
         body_sha256 or "", int(body_chars or 0), "", t))


def set_asset_index_state_in_tx(
        c: sqlite3.Connection, asset_id: str, *, state: str,
        indexed_sha256: str | None, error: str = "", body_sha256: str = "",
        body_chars: int = 0, ts: str | None = None) -> bool:
    if state not in ASSET_INDEX_STATES:
        raise ValueError(f"invalid asset index state {state!r}")
    if state == "indexed" and not indexed_sha256:
        raise ValueError("indexed asset state requires indexed_sha256")
    if not _has_table(c, "asset_index_state"):
        return False
    t = ts or _now()
    row = c.execute("SELECT * FROM asset_index_state WHERE asset_id=?",
                    (asset_id,)).fetchone()
    error = (error or "")[:500]
    if row is None:
        c.execute(
            "INSERT INTO asset_index_state(asset_id, state, indexed_sha256, "
            "indexed_at, body_sha256, body_chars, error, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (asset_id, state, indexed_sha256,
             t if state == "indexed" else None, body_sha256 or "",
             int(body_chars or 0), error, t))
        return True
    if (row["state"] == state and
            (row["indexed_sha256"] or None) == (indexed_sha256 or None) and
            (row["error"] or "") == error and
            (row["body_sha256"] or "") == (body_sha256 or "") and
            int(row["body_chars"] or 0) == int(body_chars or 0)):
        return False
    indexed_at = row["indexed_at"]
    if state == "indexed" and (
            row["state"] != "indexed" or
            (row["indexed_sha256"] or None) != (indexed_sha256 or None)):
        indexed_at = t
    c.execute(
        "UPDATE asset_index_state SET state=?, indexed_sha256=?, indexed_at=?, "
        "body_sha256=?, body_chars=?, error=?, updated_at=? WHERE asset_id=?",
        (state, indexed_sha256, indexed_at, body_sha256 or "",
         int(body_chars or 0), error, t, asset_id))
    return True


def validate_asset_in_tx(db, c: sqlite3.Connection, asset_id: str, *,
                         cfg=None, root=None) -> dict[str, Any]:
    """Validate one asset's bytes against its immutable row (no commit).

    Updates ``assets.status`` and ``asset_index_state`` only; never touches
    the file or any asset/origin/component row.
    """
    from .asset_store import AssetStore
    asset = c.execute("SELECT * FROM assets WHERE asset_id=?",
                      (asset_id,)).fetchone()
    if not asset:
        return {"ok": False, "asset_id": asset_id, "changed": False,
                "error": "asset not found"}
    asset = dict(asset)
    if root is None:
        root = infer_db_root(db.path)
    store = AssetStore(cfg, db, root=root)
    path = _get_asset_path(store, asset)
    kind = str(asset["kind"])
    old_status = str(asset["status"])
    old_row = c.execute("SELECT * FROM asset_index_state WHERE asset_id=?",
                        (asset_id,)).fetchone()
    ts = _now()
    new_status = old_status
    state = "error"
    indexed_sha = None
    error = ""
    body_sha = ""
    body_chars = 0
    actual_sha = None
    if not path or not _io_path(path).is_file():
        new_status, state = "missing", "missing"
        error = "asset file not found"
    else:
        try:
            st = _io_path(path).stat()
            data = _read_asset_bytes(path)
            actual_sha = _sha256_bytes(data)
            if st.st_size != int(asset["size"]) or actual_sha != str(asset["sha256"]):
                new_status, state = "error", "error"
                error = (f"file size/sha256 mismatch (disk size={st.st_size}, "
                         f"row size={asset['size']})")
            else:
                new_status, state = "available", "indexed"
                indexed_sha = str(asset["sha256"])
                if kind == "md":
                    text = data.decode("utf-8", errors="replace")
                    body_sha = _sha256_text(text)
                    body_chars = len(text)
        except OSError as e:
            new_status, state = "error", "error"
            error = f"asset file unreadable: {e}"
    changed_status = new_status != old_status
    if changed_status:
        c.execute("UPDATE assets SET status=?, updated_at=? WHERE asset_id=?",
                  (new_status, ts, asset_id))
    if (old_row is not None and old_row["state"] == state and
            (old_row["indexed_sha256"] or None) == (indexed_sha or None) and
            (old_row["error"] or "") == error):
        # keep the existing optional body metadata; nothing derived changed
        body_sha = old_row["body_sha256"] or ""
        body_chars = int(old_row["body_chars"] or 0)
    changed_state = set_asset_index_state_in_tx(
        c, asset_id, state=state, indexed_sha256=indexed_sha, error=error,
        body_sha256=body_sha, body_chars=body_chars, ts=ts)
    changed = bool(changed_status or changed_state)
    return {"ok": state == "indexed", "asset_id": asset_id, "changed": changed,
            "status": new_status, "state": state, "sha256": asset["sha256"],
            "actual_sha256": actual_sha, "error": error,
            "old_state": old_row["state"] if old_row else None,
            "old_status": old_status, "kind": kind}
