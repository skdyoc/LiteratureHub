"""Local MCP allow-list. These tools never enter the writable HTTP audit flow."""
from __future__ import annotations

import base64
import hashlib
import math
import os

from . import registry, service
from .errors import ToolError
from .registry import ToolSpec
from .tools import _int, _obj
from ..asset_store import _io_path
from ..services import assets


def _select(data, fields):
    return {k: data[k] for k in fields.split() if k in data}


def _paper(t, paper_id):
    row = registry.get("get_paper").handler(t, {"paper_id": paper_id})
    result = _select(row, "id title authors journal year doi kind tags keywords abstract volume issue pages")
    result["files"] = [_select(f, "id kind sha256 size status role") for f in row["files"]]
    if not any(f.get("kind") in {"pdf", "md"} for f in result["files"]):
        result["evidence"] = "abstract_only" if result.get("abstract") else "metadata_only"
        result["note"] = "仅有摘要，未读取全文。" if result.get("abstract") else "仅有元数据。"
    return result


def _missing(t, pid, kind):
    paper = _paper(t, pid)
    other = "pdf" if kind == "md" else "md"
    try:
        assets.resolve_file(t.cfg, t.db, pid, other)
    except (assets.FileNotFound, assets.FileUnavailable):
        abstract = paper.get("abstract") or ""
        return {"paper_id": pid, "available": False, "abstract": abstract,
                "evidence": "abstract_only" if abstract else "metadata_only",
                "note": "仅有摘要，未读取全文。" if abstract else "仅有元数据，无可用全文。"}
    return {"paper_id": pid, "available": False, "available_kind": other,
            "note": f"无可用 {kind} 附件，请使用 get_fulltext 读取 {other}。"}


def _read_pdf(t, args, *, image):
    import pymupdf

    pid = args["paper_id"]
    first = args["page"] if image else args["start_page"]
    last = args.get("end_page", first)
    if not first <= last < first + 10:
        raise ToolError("invalid_page_range", "每次最多读取连续 10 页。")
    try:
        path, _ = assets.resolve_file(t.cfg, t.db, pid, "pdf")
    except (assets.FileNotFound, assets.FileUnavailable):
        return _missing(t, pid, "pdf")

    path = _io_path(path)
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(block)
    source = {"paper_id": pid, "sha256": checksum.hexdigest(), "kind": "pdf"}
    with pymupdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ToolError("pdf_unavailable", "PDF 无法读取。")
        if last > len(doc):
            raise ToolError("page_out_of_range", "超出 PDF 页数。")
        result = {**source, "page_count": len(doc), "available": True}
        if image:
            page = doc[first - 1]
            side = max(page.rect.width, page.rect.height)
            if not math.isfinite(side) or side <= 0:
                raise ToolError("invalid_page_size", "无效页面尺寸。")
            zoom = min(3.0, args.get("max_side", 1280) / side)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            data = pix.tobytes("jpeg", jpg_quality=82)
            if len(data) > 2_000_000:
                raise ToolError("image_too_large", "请降低 max_side。")
            result.update(page=first, width=pix.width, height=pix.height,
                          citation={**source, "page": first},
                          image=base64.b64encode(data).decode("ascii"))
        else:
            result["pages"] = []
            for number in range(first, last + 1):
                text = doc[number - 1].get_text() or ""
                limit = args.get("chars_per_page", 4000)
                result["pages"].append({"page": number, "text": text[:limit],
                                        "truncated": len(text) > limit,
                                        "citation": {**source, "page": number}})
            if not any(p["text"].strip() for p in result["pages"]):
                result["note"] = "无可提取文本，请用 get_pdf_page_image 查看原页。"
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_ino, after.st_size, after.st_mtime_ns):
        raise ToolError("stale_asset", "读取期间附件已更新。")
    return result


def _annotations(t, args):
    from ..services.reading import get_reading

    pid = args["paper_id"]
    try:
        state = get_reading(t.db, t.cfg, pid)
    except LookupError as exc:
        raise ToolError("paper_not_found", "文献不存在。") from exc
    items = [a for a in state["annotations"] if "page" not in args or a["page"] == args["page"]]
    offset, limit = args.get("offset", 0), args.get("limit", 20)
    selected = []
    for item in items[offset:offset + limit]:
        row = _select(item, "id page kind quote note rect created_at")
        row["citation"] = {"paper_id": pid, "sha256": state["sha256"], "page": row["page"]}
        selected.append(row)
    return {"paper_id": pid, "sha256": state["sha256"], "annotations": selected,
            "offset": offset, "total": len(items), "has_more": offset + limit < len(items)}


_PAGE = _int(minimum=1, maximum=1_000_000)
_PID = _int(minimum=1, maximum=2**63 - 1)
TOOLS = {name: registry.get(name) for name in ("search_papers", "get_paper", "get_fulltext")}
TOOLS.update({
    "get_pdf_pages": ToolSpec(
        "get_pdf_pages", "读取 PDF 页段", "从第 1 页计数，含结束页，默认一页，最多 10 页。",
        _obj({"paper_id": _PID, "start_page": _PAGE, "end_page": _PAGE,
              "chars_per_page": _int(minimum=100, maximum=8000)},
             required=("paper_id", "start_page")),
        handler=lambda t, a: _read_pdf(t, a, image=False)),
    "get_pdf_page_image": ToolSpec(
        "get_pdf_page_image", "查看 PDF 页图", "将指定页渲染成 JPEG，页码从 1 开始。",
        _obj({"paper_id": _PID, "page": _PAGE, "max_side": _int(minimum=256, maximum=1600)},
             required=("paper_id", "page")),
        handler=lambda t, a: _read_pdf(t, a, image=True)),
    "get_annotations": ToolSpec(
        "get_annotations", "读取批注", "读取当前 PDF 版本的批注，可按页过滤，页码从 1 开始。",
        _obj({"paper_id": _PID, "page": _PAGE, "offset": _int(minimum=0, maximum=100000),
              "limit": _int(minimum=1, maximum=50)}, required=("paper_id",)),
        handler=_annotations),
})


def call(ctx, name, args):
    spec = TOOLS[name]
    if not ctx.read_only or not ctx.require_db().read_only or not spec.read_only or spec.external_sources:
        raise ToolError("permission_denied", "仅允许本地只读工具。")
    principal = {"client_id": "local-stdio", "scopes": ["tools:read"]}
    service._require_scope(principal, spec)
    service.validate_value(spec.input_schema, args)
    t = service.tool_context(ctx, principal)
    if name == "get_paper":
        return _paper(t, args["paper_id"])
    try:
        result = spec.handler(t, args)
    except ToolError as exc:
        if name == "get_fulltext" and exc.code in {"file_not_found", "file_unavailable"}:
            return _missing(t, args["paper_id"], args.get("kind", "md"))
        raise
    if name == "search_papers":
        for row in result["items"]:
            row.pop("folder", None)
    if name == "get_fulltext":
        result["source"].pop("rel_path", None)
        result.pop("cursor", None)
        if result.get("note"):
            raise ToolError("pdf_unavailable", "无法提取 PDF 正文。")
    return result
