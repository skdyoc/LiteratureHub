"""Preserve reading state on merge and resolve only a paper's own PDF versions."""
from __future__ import annotations

import hashlib
import re

from ..asset_store import _io_path


def _exists(c, name):
    return c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()


def move_in_tx(c, merge_id, keep_id, drop_id):
    if not _exists(c, "pdf_reading"):
        return
    rows = c.execute("SELECT * FROM pdf_reading WHERE paper_id=?", (drop_id,)).fetchall()
    if not rows:
        return
    # Preserve the keeper's current page. Restore the other paper's independent
    # position on undo even after the keeper continues reading the same PDF.
    c.execute("""CREATE TABLE IF NOT EXISTS pdf_reading_moves (
        merge_id INTEGER NOT NULL, reading_id INTEGER NOT NULL, sha256 TEXT NOT NULL,
        page INTEGER, offset REAL, created_at TEXT NOT NULL,
        PRIMARY KEY (merge_id, reading_id))""")
    for r in rows:
        position = r["kind"] == "position"
        c.execute("INSERT INTO pdf_reading_moves VALUES(?,?,?,?,?,?)",
                  (merge_id, r["id"], r["sha256"], r["page"] if position else None,
                   r["offset"], r["created_at"]))
    c.execute("DELETE FROM pdf_reading WHERE paper_id=? AND kind='position'", (drop_id,))
    c.execute("UPDATE pdf_reading SET paper_id=? WHERE paper_id=?", (keep_id, drop_id))


def restore_in_tx(c, merge_id, keep_id, drop_id):
    if not _exists(c, "pdf_reading_moves"):
        return
    rows = c.execute("SELECT * FROM pdf_reading_moves WHERE merge_id=?", (merge_id,)).fetchall()
    for r in rows:
        if r["page"] is not None:
            c.execute("""INSERT INTO pdf_reading
                (paper_id,sha256,kind,page,offset,quote,note,created_at)
                VALUES(?,?,'position',?,?,'','',?)""",
                      (drop_id, r["sha256"], r["page"], r["offset"], r["created_at"]))
        else:
            changed = c.execute("UPDATE pdf_reading SET paper_id=? WHERE id=? AND paper_id=? "
                                "AND sha256=? AND created_at=? AND kind!='position'",
                                (drop_id, r["reading_id"], keep_id, r["sha256"], r["created_at"]))
            if changed.rowcount != 1:
                raise ValueError("批注归属已改变，请先撤销后续合并。")
    c.execute("DELETE FROM pdf_reading_moves WHERE merge_id=?", (merge_id,))


def version_bytes(db, cfg, paper_id, digest):
    if not re.fullmatch("[a-f0-9]{64}", digest):
        return None
    with db._lock:
        if not db.is_v2:
            return None
        rows = db._conn.execute(
            "SELECT a.* FROM paper_assets p JOIN assets a USING(asset_id) "
            "WHERE p.paper_id=? AND a.kind='pdf' AND a.sha256=?",
            (paper_id, digest)).fetchall()
    store = db._asset_store_for(cfg=cfg, root=cfg.root)
    for row in rows:
        try:
            path = store.resolve_asset_path(row)
            if path:
                data = _io_path(path).read_bytes()
                if hashlib.sha256(data).hexdigest() == digest:
                    return data
        except OSError:
            continue
    return None
