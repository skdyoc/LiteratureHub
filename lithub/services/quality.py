"""Read-only PDF checks shared by acquisition and library inspection."""
from __future__ import annotations

from collections import defaultdict
import hashlib
from pathlib import Path
import re
import threading

from .. import pdfcheck
from ..asset_store import _io_path
from ..pathnorm import strip_long_prefix

# MuPDF documents must not be processed concurrently by acquisition workers.
_PDF_LOCK = threading.Lock()
_LABELS = {
    "has_pdf": "已关联 PDF", "has_md": "已关联 Markdown", "no_attachments": "两种附件均未关联",
    "readable": "PDF 可读", "invalid": "PDF 损坏", "missing": "缺 PDF", "unchecked": "PDF 未确认",
    "indexed": "有正文索引", "no_body": "无正文索引", "missing_doi": "待补 DOI",
    "suspected_incomplete": "疑似缺页", "repaired": "打开时自动修复", "changed": "文件有变化",
    "convertible": "可转 Markdown", "review": "需复核",
}


def _links(db, paper_id=None):
    if db.is_v2:
        sql = """SELECT pa.paper_id, a.asset_id, a.kind, a.storage_rel, a.origin_path,
                        a.sha256, a.size FROM paper_assets pa JOIN assets a USING(asset_id)
                 WHERE pa.status <> 'superseded' AND a.kind IN ('pdf','md')"""
        order = " ORDER BY pa.role='primary' DESC, pa.link_id"
    else:
        sql = """SELECT paper_id, NULL AS asset_id, kind, NULL AS storage_rel,
                        path AS origin_path, sha256, size FROM files
                 WHERE status <> 'superseded' AND kind IN ('pdf','md')"""
        order = " ORDER BY id"
    args = ()
    if paper_id is not None:
        sql += " AND paper_id=?"
        args = (int(paper_id),)
    return [dict(row) for row in db._conn.execute(sql + order, args)]


def _unresolved(store, asset):
    # resolve_asset_path suppresses stat errors. A disconnected drive, share or
    # permissions failure should never make an acquisition overwrite a file.
    candidates = []
    if asset["storage_rel"]:
        candidates.append(store.root / asset["storage_rel"])
    if asset["origin_path"]:
        candidates.append(Path(asset["origin_path"]))
        if store.cfg:
            candidates.append(store.cfg.map_path(asset["origin_path"]))
    for path in candidates:
        path = Path(strip_long_prefix(str(path)))
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            return "unchecked", "附件路径或网络共享不可用"
        try:
            _io_path(path).stat()
        except (FileNotFoundError, NotADirectoryError):
            if path.anchor and not Path(path.anchor).exists():
                return "unchecked", "附件所在磁盘不可用"
        else:
            return "unchecked", "附件路径不可读取"
    return "missing", "找不到已关联的 PDF 文件"


def _parse(data, result, deep):
    try:
        import pymupdf
    except (ImportError, OSError, RuntimeError):
        return "unchecked", "PDF 解析组件不可用"
    if b"%PDF-" not in data[:1024]:
        return "invalid", "空文件或缺少 PDF 文件头"
    # Same trailer/linearization rules as pdfcheck, using the existing buffer.
    # Small generated PDFs can be structurally valid, so count their pages too.
    head = data[:2048]
    lengths = re.findall(rb"/L\s+(\d{1,18})\b", head) if b"/Linearized" in head else ()
    short = any(len(data) < int(length) * .9 for length in lengths)
    truncated = short or pdfcheck.TRAILER not in data[-pdfcheck.TRAILER_WINDOW:]
    try:
        with _PDF_LOCK, pymupdf.open(stream=data, filetype="pdf") as doc:
            if doc.needs_pass:
                return "unchecked", "PDF 需要密码"
            pages = result["pages"] = doc.page_count
            result["repaired"] = bool(doc.is_repaired)
            if pages <= 0:
                result["suspected_incomplete"] = True
                return "invalid", "PDF 为 0 页" + ("，文件截断" if truncated else "")
            if not truncated:
                for page in (range(pages) if deep else sorted({0, pages - 1})):
                    doc.load_page(page)
                result["repaired"] = bool(doc.is_repaired)
    except (MemoryError, OSError):
        return "unchecked", "资源不足或读取失败"
    except (ValueError, RuntimeError, IndexError, OverflowError, pymupdf.FileDataError):
        if not truncated:
            return "invalid", "PDF 无法解析或页面不可读"
    if truncated:
        result["suspected_incomplete"] = True
        return "invalid", ("PDF 文件截断，长度不足文件头声明值的 90%" if short
                           else "PDF 文件截断，末尾缺少结束标记")
    parts = ["PDF 可读"]
    if result["repaired"]:
        parts.append("打开时自动修复，原件未改动")
    if pages == 1:
        result["suspected_incomplete"] = True
        parts.append("仅 1 页，请确认是否完整")
    return "readable", "，".join(parts)


def _empty():
    return dict(status="missing", reason="未关联 PDF", pages=None, asset_id=None,
                integrity="unchecked", suspected_incomplete=False, repaired=False)


def _probe(store, asset, deep):
    result = _empty()
    result["asset_id"] = asset["asset_id"]
    try:
        path = store.resolve_asset_path(asset)
        if path is None:
            result["status"], result["reason"] = _unresolved(store, asset)
            return result
        path = _io_path(path)
        before = path.stat()
        data = path.read_bytes()
        after = path.stat()
        if (before.st_size != len(data) or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ino != after.st_ino):
            return dict(result, status="unchecked", reason="检查时文件发生变化，请重试")
    except (OSError, ValueError, RuntimeError, MemoryError):
        return dict(result, status="unchecked", reason="文件暂不可访问，请检查权限、磁盘或网络")
    if deep and asset["sha256"]:
        matches = len(data) == asset["size"] and hashlib.sha256(data).hexdigest() == asset["sha256"].lower()
        result["integrity"] = "matched" if matches else "changed"
    result["status"], result["reason"] = _parse(data, result, deep)
    return result


def _best(checks):
    priority = {"readable": 0, "unchecked": 1, "invalid": 2, "missing": 3}
    return min(checks, key=lambda x: priority[x["status"]], default=_empty())


def pdf_health(db, cfg, paper_id, *, deep=False):
    """Select a readable active PDF if available, without changing stored flags."""
    store = db._asset_store_for(cfg=cfg, root=getattr(cfg, "root", None))
    with db._lock:
        assets = _links(db, paper_id)
    checks = []
    for asset in assets:
        if asset["kind"] == "pdf":
            check = _probe(store, asset, deep)
            if check["status"] == "readable":
                return check
            checks.append(check)
    return _best(checks)


def _fingerprint(store, asset):
    try:
        path = store.resolve_asset_path(asset)
        if path is not None:
            stat = _io_path(path).stat()
            return (str(path), stat.st_size, stat.st_mtime_ns, stat.st_ino,
                    stat.st_ctime_ns, asset["sha256"], asset["size"])
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def inspect_library(db, cfg, *, deep=True, reuse=False):
    """Snapshot metadata first. No DB lock is held during filesystem access."""
    store = db._asset_store_for(cfg=cfg, root=getattr(cfg, "root", None))
    with db._lock:
        sql = """SELECT p.id AS paper_id, COALESCE(NULLIF(p.title,''), p.folder) AS title,
                        COALESCE(NULLIF(trim(p.doi),''),p.doi_normalized,'') AS doi"""
        if db.is_v2:
            sql += """, COALESCE(i.body_status,'missing') AS body_status,
                      COALESCE(i.body_chars,0) AS body_chars FROM papers p
                      LEFT JOIN paper_index_status i ON i.paper_id=p.id"""
        else:
            sql += """, 'legacy' AS body_status, COALESCE(length(f.md_body),0) AS body_chars
                      FROM papers p LEFT JOIN papers_fts f ON f.papers_id=p.id"""
        papers = [dict(row) for row in db._conn.execute(sql + " ORDER BY p.id")]
        links = _links(db)
    grouped = defaultdict(list)
    for link in links:
        grouped[link["paper_id"]].append(link)
    ids = {key: [] for key in _LABELS}
    # Explicit inspections always re-read files. Smart groups may reuse only
    # stable deep probes from this database instance, never write to disk.
    previous = db.smart_probes if reuse and deep else {}
    probes = {}
    cache = {}
    for paper in papers:
        pid = paper["paper_id"]
        checks = []
        has_md = False
        for asset in grouped[pid]:
            if asset["kind"] == "md":
                has_md = True
                continue
            key = asset["asset_id"] or (asset["origin_path"], asset["sha256"], asset["size"])
            if key not in cache:
                stamp = _fingerprint(store, asset) if deep else None
                check = previous.get(stamp) or _probe(store, asset, deep)
                if stamp and check["status"] in ("readable", "invalid"):
                    probes[stamp] = check
                cache[key] = check
            checks.append(cache[key])
        best = _best(checks)
        indexed = paper["body_chars"] > 0 and paper["body_status"] in ("indexed", "partial", "legacy")
        changed = any(c["integrity"] == "changed" for c in checks)
        suspect = any(c["suspected_incomplete"] for c in checks)
        repaired = any(c["repaired"] for c in checks)
        review = (changed or suspect or repaired or any(c["status"] != "readable" for c in checks)
                  or paper["body_status"] in ("partial", "error", "stale"))
        flags = dict(has_pdf=bool(checks), has_md=has_md, no_attachments=not checks and not has_md,
                     indexed=indexed, no_body=not indexed, missing_doi=not paper["doi"].strip(),
                     suspected_incomplete=suspect, repaired=repaired, changed=changed,
                     convertible=best["status"] == "readable" and not indexed, review=review)
        categories = [best["status"]] + [k for k, v in flags.items() if v]
        for category in categories:
            ids[category].append(pid)
        paper.update(best, categories=categories, attachments=checks)
    if deep:
        db.smart_probes = probes
        db.smart_quality = {k: frozenset(ids[k]) for k in ("convertible", "review")}
    counts = {key: len(values) for key, values in ids.items()}
    summary = "  ·  ".join([f"共 {len(papers)} 篇"] + [
        f"{_LABELS[k]} {counts[k]}" for k in ("has_pdf", "readable", "indexed", "no_attachments", "review")])
    return dict(ok=True, deep=deep, total=len(papers), counts=counts, paper_ids=ids,
                labels=dict(_LABELS), summary=summary, items=papers)
