"""Versioned reading state. Rectangles use fractions of the displayed, rotated page."""
from __future__ import annotations

import hashlib
import json

from ..asset_store import _io_path
from ..db import now
from .assets import resolve_file
from .quality import _PDF_LOCK


def _snapshot(db, cfg, paper_id):
    if not db.paper_row(paper_id):
        raise LookupError("找不到这篇文献")
    try:
        path, _ = resolve_file(cfg, db, paper_id, "pdf")
        data = _io_path(path).read_bytes()
    except (LookupError, OSError):
        return "", None
    return hashlib.sha256(data).hexdigest(), data


def _state(conn, paper_id, digest):
    result = dict(ok=True, paper_id=paper_id, sha256=digest, position=None,
                  annotations=[], previous=[])
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='pdf_reading'").fetchone():
        return result
    for row in conn.execute("SELECT * FROM pdf_reading WHERE paper_id=? ORDER BY id DESC",
                            (paper_id,)):
        current = row["sha256"] == digest
        if row["kind"] == "position":
            if current:
                result["position"] = dict(page=row["page"], offset=row["offset"])
            continue
        item = dict(row)
        del item["offset"]
        item["rect"] = json.loads(item["rect"])
        result["annotations" if current else "previous"].append(item)
    return result


def get_reading(db, cfg, paper_id):
    """Read without installing a schema, including on a read-only connection."""
    with db._lock:
        digest, _ = _snapshot(db, cfg, paper_id)
        return _state(db._conn, paper_id, digest)


def _unit(value):
    return type(value) in (int, float) and 0 <= value <= 1


def selected_text(page, rect):
    import pymupdf

    x0, y0, x1, y1 = rect
    box = page.rect
    clip = pymupdf.Rect(x0 * box.width, y0 * box.height,
                        x1 * box.width, y1 * box.height) * page.derotation_matrix
    return page.get_text("text", clip=clip, sort=True).strip()


def _validate(data, body):
    position = "position" in body
    key = "position" if position else "annotation"
    item = body.get(key)
    if set(body) != {"sha256", key} or not isinstance(item, dict):
        raise ValueError("请提交一条阅读位置或批注")
    page = item.get("page")
    if type(page) is not int or page < 1:
        raise ValueError("页码无效")
    if position:
        offset = item.get("offset", 0)
        if set(item) - {"page", "offset"} or not _unit(offset):
            raise ValueError("阅读位置无效")
    else:
        kind, rect, note = item.get("kind"), item.get("rect"), item.get("note", "")
        if set(item) - {"page", "kind", "rect", "note"} or kind not in ("text", "figure"):
            raise ValueError("批注类型或字段无效")
        if (not isinstance(rect, list) or len(rect) != 4 or not all(map(_unit, rect))
                or rect[0] >= rect[2] or rect[1] >= rect[3]):
            raise ValueError("选区无效")
        if not isinstance(note, str) or len(note) > 10000:
            raise ValueError("批注内容最多 10000 字")
    import pymupdf

    try:
        with _PDF_LOCK, pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass or page > doc.page_count:
                raise ValueError("PDF 已加密或页码超出范围")
            if position:
                return "position", page, offset, None, "", ""
            quote = selected_text(doc[page - 1], rect) if kind == "text" else ""
    except (pymupdf.FileDataError, RuntimeError, IndexError) as exc:
        raise ValueError("无法读取 PDF 页面") from exc
    if kind == "text" and not quote:
        raise ValueError("选区内没有可提取的文字，请使用图表框选")
    return kind, page, None, json.dumps(rect), quote, note.strip()


def save_reading(db, cfg, paper_id, body):
    with db.tx() as conn:
        digest, data = _snapshot(db, cfg, paper_id)
        if not data or not isinstance(body, dict) or body.get("sha256") != digest:
            raise ValueError("PDF 已更换或不可读取，请重新打开")
        values = _validate(data, body)
        conn.execute("""CREATE TABLE IF NOT EXISTS pdf_reading (
            id INTEGER PRIMARY KEY, paper_id INTEGER NOT NULL REFERENCES papers(id) ON DELETE CASCADE,
            sha256 TEXT NOT NULL, kind TEXT NOT NULL, page INTEGER NOT NULL, offset REAL,
            rect TEXT, quote TEXT NOT NULL, note TEXT NOT NULL, created_at TEXT NOT NULL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS pdf_reading_paper ON pdf_reading(paper_id,id)")
        if values[0] == "position":
            conn.execute("DELETE FROM pdf_reading WHERE paper_id=? AND sha256=? AND kind='position'",
                         (paper_id, digest))
        conn.execute("""INSERT INTO pdf_reading
            (paper_id,sha256,kind,page,offset,rect,quote,note,created_at)
            VALUES (?,?,?,?,?,?,?,?,?)""", (paper_id, digest, *values, now()))
        return _state(conn, paper_id, digest)
