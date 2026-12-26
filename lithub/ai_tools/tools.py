"""The first batch of 14 built-in AI tools (2.0-b2).

All handlers call the service layer (``lithub.services.*``); none of them
opens SQLite directly or accepts arbitrary local filesystem paths.  Mutating
tools are flagged ``read_only=False`` and go through preview -> confirm ->
execute (see ``lithub.ai_tools.service``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from fastapi import HTTPException

from ..asset_store import active_state_token
from ..connectors.base import NotConfigured, RemoteError
from ..services import ai as ai_service
from ..services import assets as assets_service
from ..services import importing as importing_service
from ..services import library as library_service
from ..services import operations
from ..services import papers as papers_service
from ..services import tasks as tasks_service
from .errors import ToolError
from .registry import ToolContext, ToolSpec, register


def _obj(props: dict, *, required: tuple[str, ...] = (),
         additional: bool = False) -> dict:
    return {"type": "object", "properties": props,
            "required": list(required),
            "additionalProperties": additional}


def _out(props: dict, *, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": props,
            "required": list(required), "additionalProperties": True}


def _int(desc: str = "", **kw) -> dict:
    d = {"type": "integer"}
    if desc:
        d["description"] = desc
    d.update(kw)
    return d


def _str(desc: str = "", **kw) -> dict:
    d = {"type": "string"}
    if desc:
        d["description"] = desc
    d.update(kw)
    return d


def _bool(desc: str = "") -> dict:
    d = {"type": "boolean"}
    if desc:
        d["description"] = desc
    return d


def _map_task_error(e: tasks_service.TaskError) -> ToolError:
    return ToolError(e.code or "task_error", str(e), status_code=e.status_code,
                     details=e.details)


# ------------------------------------------------------------------ search

def _h_search_papers(t: ToolContext, args: dict) -> dict:
    query = args.get("query", "")
    rows = papers_service.search(
        t.db, query=query, year=args.get("year"),
        has_pdf=args.get("has_pdf"), has_md=args.get("has_md"),
        tag=args.get("tag", ""), sort=args.get("sort", "updated_desc"),
        mode=args.get("mode", "word"), group_id=args.get("group_id"),
        kind=args.get("kind"))
    limit = int(args.get("limit", 50))
    offset = int(args.get("offset", 0))
    page = rows[offset:offset + limit]
    items = [{k: r.get(k) for k in
              ("id", "title", "year", "journal", "doi", "kind",
               "pdf_status", "md_status", "folder")} for r in page]
    return {"total": len(rows), "count": len(items), "offset": offset,
            "limit": limit, "items": items}


# ------------------------------------------------------------------ detail

def _h_get_paper(t: ToolContext, args: dict) -> dict:
    try:
        return papers_service.get_paper(t.cfg, t.db, int(args["paper_id"]))
    except papers_service.PaperNotFound:
        raise ToolError("paper_not_found",
                        f"paper {args['paper_id']} not found", status_code=404)


def _h_get_fulltext(t: ToolContext, args: dict) -> dict:
    """Read a bounded, resumable slice of the indexed asset.

    Cursor is an opaque url-safe JSON token. Markdown cursors use a
    character offset. PDF cursors use page and character offsets, so a client
    can continue a long document without guessing how many pages were
    returned. The response carries the asset hash and relative path as the
    provenance anchor.
    """
    pid = int(args["paper_id"])
    kind = args.get("kind", "md")
    max_chars = max(100, min(int(args.get("max_chars", 8000)), 50000))
    cursor_raw = args.get("cursor")
    state = {"offset": 0, "page": 0, "page_offset": 0}
    if cursor_raw:
        try:
            padding = "=" * (-len(str(cursor_raw)) % 4)
            state.update(json.loads(base64.urlsafe_b64decode(
                (str(cursor_raw) + padding).encode("ascii")).decode("utf-8")))
        except Exception as e:
            raise ToolError("invalid_arguments", "cursor is invalid",
                            status_code=422,
                            details={"cursor_error": type(e).__name__})
    try:
        p, f = assets_service.resolve_file(t.cfg, t.db, pid, kind)
    except assets_service.FileNotFound as e:
        raise ToolError("file_not_found", str(e), status_code=404,
                        details={"paper_id": pid, "kind": kind})
    except assets_service.FileUnavailable as e:
        raise ToolError("file_unavailable", str(e), status_code=410,
                        details={"paper_id": pid, "kind": kind})
    if any(type(state.get(key)) is not int or state[key] < 0
           for key in ("offset", "page", "page_offset")):
        raise ToolError("invalid_arguments", "cursor offsets are invalid",
                        status_code=422)
    text = ""
    next_state = None
    pages = []
    note = ""
    try:
        with p.open("rb") as handle:
            opened_stat = os.fstat(handle.fileno())
            if kind == "md":
                data = handle.read()
                digest = hashlib.sha256(data).hexdigest()
            else:
                checksum = hashlib.sha256()
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    checksum.update(chunk)
                digest = checksum.hexdigest()
            size = handle.tell()
    except OSError as e:
        raise ToolError("file_unavailable", str(e), status_code=410) from e
    version = {"paper_id": pid, "kind": kind, "sha256": digest,
               "file_id": f.get("id"), "asset_state": active_state_token(t.db, pid, kind)}
    if cursor_raw and any(state.get(key) != value for key, value in version.items()):
        raise ToolError("stale_cursor", "cursor does not match this asset version",
                        status_code=409)
    if kind == "md":
        full = data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")
        start = state["offset"]
        end = min(len(full), start + max_chars)
        text = full[start:end]
        if end < len(full):
            next_state = {"offset": end}
    else:
        try:
            import pymupdf
            chunks = []
            with pymupdf.open(p) as doc:
                page = state["page"]
                page_offset = state["page_offset"]
                remaining = max_chars
                while page < len(doc) and remaining > 0 and len(pages) < 64:
                    page_text = doc[page].get_text() or ""
                    part = page_text[page_offset:page_offset + remaining]
                    if part:
                        chunks.append(part)
                        pages.append(page + 1)
                        remaining -= len(part)
                    consumed = page_offset + len(part)
                    if consumed < len(page_text):
                        next_state = {"page": page, "page_offset": consumed}
                        break
                    page += 1
                    page_offset = 0
                if next_state is None and page < len(doc):
                    next_state = {"page": page, "page_offset": 0}
            text = "".join(chunks)
        except ImportError:
            note = "pymupdf is not installed; PDF text extraction unavailable"
        except Exception as e:
            note = f"PDF text extraction failed: {type(e).__name__}: {e}"
    try:
        current_stat = p.stat()
    except OSError as e:
        raise ToolError("file_unavailable", str(e), status_code=410) from e
    if ((opened_stat.st_ino, opened_stat.st_size, opened_stat.st_mtime_ns)
            != (current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns)):
        raise ToolError("stale_cursor", "asset changed during text extraction",
                        status_code=409)
    next_cursor = None
    if next_state is not None:
        raw = json.dumps({**version, **next_state}, sort_keys=True, separators=(",", ":"))
        next_cursor = base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")
    source = {
        **version, "asset_version": digest, "size": size,
        "rel_path": f.get("rel_path") or f.get("managed_name"),
        "pages": pages,
        **({"start_offset": state["offset"], "end_offset": end} if kind == "md"
           else {"start_page": state["page"] + 1, "start_offset": state["page_offset"]}),
    }
    return {
        "paper_id": pid, "kind": kind, "available": True,
        "sha256": digest, "size": size,
        "text": text, "chars": len(text), "truncated": next_cursor is not None,
        "has_more": next_cursor is not None, "next_cursor": next_cursor,
        "cursor": cursor_raw, "source": source, "note": note,
    }


# ----------------------------------------------------------------- imports

def _h_import_paper(t: ToolContext, args: dict) -> dict:
    try:
        root = importing_service.check_import_root_allowed(
            t.cfg, t.db, args["root"])
    except PermissionError as e:
        raise ToolError("import_root_not_allowed", str(e), status_code=403)
    enrich = args.get("enrich")
    if enrich is None:
        enrich = bool(t.cfg.get("import_defaults.enrich", True))
    try:
        task, rdict = operations.queue_import_folder(
            t.cfg, t.db, t.manager, str(root), bool(enrich),
            idempotency_key=args.get("idempotency_key"),
            created_by=str(t.principal.get("client_id") or ""))
    except ValueError as e:
        raise ToolError("invalid_arguments", str(e), status_code=422)
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    summary = task.get("result") or {}
    return {
        "task_id": task["id"], "status": task["status"],
        "reused": bool(rdict.get("reused")),
        "root": rdict["root"],
        "papers_count": summary.get("papers_count"),
        "errors_count": summary.get("errors_count"),
        "papers": [],
        "errors": [],
    }


# --------------------------------------------------------- download/convert

def _h_download_pdf(t: ToolContext, args: dict) -> dict:
    pid = int(args["paper_id"])
    try:
        papers_service.paper_or_404(t.db, pid)
    except papers_service.PaperNotFound:
        raise ToolError("paper_not_found", f"paper {pid} not found",
                        status_code=404)
    from .. import main as m
    chains = args.get("chains")
    chain_name = args.get("chain")
    if chains and chain_name:
        raise ToolError("invalid_arguments", "provide either chain or chains",
                        status_code=422)
    if not chains:
        chain_name = chain_name or t.cfg.get("acquire.default_chain") or "multisource"
    try:
        resp = m._start_chain_batch(
            m.AcquireBatchBody(
                paper_ids=[pid], chain=chain_name, chains=chains,
                convert=bool(args.get("convert")),
                idempotency_key=args.get("idempotency_key")),
            created_by=str(t.principal.get("client_id") or ""))
    except HTTPException as e:
        code = {404: "chain_not_found", 501: "not_configured"}.get(
            e.status_code, "acquire_failed")
        raise ToolError(code, str(e.detail), status_code=e.status_code) from e
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    if resp.get("task_id") is None and resp.get("batch_id") is None:
        return {"status": "nothing_to_do", "batch_id": None,
                "eligible": [], "rejected": resp.get("rejected") or [],
                "chain": chain_name, "chains": chains or [chain_name]}
    return {
        "status": "started", "chain": chain_name, "chains": chains or [chain_name],
        "task_id": resp.get("task_id"),
        "batch_id": resp.get("batch_id"),
        "eligible": resp.get("eligible") or [],
        "rejected": resp.get("rejected") or [],
        "progress": resp.get("progress"),
        "reused": bool(resp.get("reused")),
    }


def _h_convert_pdf(t: ToolContext, args: dict) -> dict:
    pid = int(args["paper_id"])
    try:
        papers_service.paper_or_404(t.db, pid)
    except papers_service.PaperNotFound:
        raise ToolError("paper_not_found", f"paper {pid} not found",
                        status_code=404)
    from .. import main as m
    try:
        resp = m._start_convert_task_batch(
            [pid], idempotency_key=args.get("idempotency_key"),
            created_by=str(t.principal.get("client_id") or ""))
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    return {"status": (resp.get("state") if resp.get("reused") else "queued"),
            "task_id": resp.get("task_id"),
            "batch_id": resp.get("batch_id"),
            "reused": bool(resp.get("reused"))}


# --------------------------------------------------------------- metadata

_FIELD_SCHEMA = {
    "title": {"type": ["string", "null"], "maxLength": 2000},
    "year": {"type": ["integer", "null"], "minimum": 1000, "maximum": 3000},
    "journal": {"type": ["string", "null"], "maxLength": 500},
    "volume": {"type": ["string", "null"], "maxLength": 100},
    "issue": {"type": ["string", "null"], "maxLength": 100},
    "pages": {"type": ["string", "null"], "maxLength": 200},
    "doi": {"type": ["string", "null"], "maxLength": 300},
    "abstract": {"type": ["string", "null"], "maxLength": 20000},
    "notes": {"type": ["string", "null"], "maxLength": 20000},
    "keywords": {
        "oneOf": [
            {"type": "array", "items": {"type": "string", "maxLength": 100},
             "maxItems": 100},
            {"type": "string", "maxLength": 2000},
            {"type": "null"},
        ]
    },
    "authors": {
        "oneOf": [
            {"type": "array", "items": {"type": "string", "maxLength": 300},
             "maxItems": 200},
            {"type": "string", "maxLength": 4000},
            {"type": "null"},
        ]
    },
    "kind": {"type": ["string", "null"],
             "enum": ["article", "thesis", "conference", "other", None]},
}


def _h_update_metadata(t: ToolContext, args: dict) -> dict:
    pid = int(args["paper_id"])
    fields = args.get("fields") or {}
    if not isinstance(fields, dict) or not fields:
        raise ToolError("invalid_arguments", "fields must be a non-empty object",
                        status_code=422)
    conf = float(t.cfg.get("connectors.ai.confidence", 0.6))
    try:
        res = papers_service.edit_paper(t.db, pid, fields, source="ai",
                                        confidence=conf)
    except papers_service.PaperNotFound:
        raise ToolError("paper_not_found", f"paper {pid} not found",
                        status_code=404)
    except ValueError as e:
        raise ToolError("invalid_arguments", str(e), status_code=422)
    return {"paper_id": pid, **res,
            "note": "manual provenance is never overwritten by AI values"}


# ------------------------------------------------------------------- merge

def _h_merge_papers(t: ToolContext, args: dict) -> dict:
    try:
        task, result = operations.run_merge(
            t.cfg, t.db, t.manager, int(args["keep_id"]), int(args["drop_id"]),
            created_by=str(t.principal.get("client_id") or ""))
    except KeyError:
        raise ToolError("paper_not_found", "paper not found", status_code=404)
    except ValueError as e:
        raise ToolError("merge_failed", str(e), status_code=422)
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    return {"task_id": task["id"], **result}


def _h_undo_merge(t: ToolContext, args: dict) -> dict:
    try:
        task, result = operations.run_undo_merge(
            t.cfg, t.db, t.manager, int(args["merge_log_id"]),
            created_by=str(t.principal.get("client_id") or ""))
    except KeyError as e:
        raise ToolError("merge_not_found", str(e), status_code=404)
    except ValueError as e:
        raise ToolError("merge_undo_conflict", str(e), status_code=409)
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    return {"task_id": task["id"], **result}


def _h_create_group(t: ToolContext, args: dict) -> dict:
    try:
        return library_service.create_group(
            t.db, args["name"], args.get("kind", "manual"),
            args.get("criteria") or {})
    except ValueError as e:
        raise ToolError("invalid_arguments", str(e), status_code=422)
    except Exception as e:
        if "unique" in str(e).lower():
            raise ToolError("group_exists", f"group already exists: {args['name']}",
                            status_code=409)
        raise ToolError("group_create_failed", f"{type(e).__name__}: {e}",
                        status_code=400)


# ------------------------------------------------------------------- tasks

_TASK_SUMMARY_KEYS = (
    "id", "task_type", "status", "created_by", "legacy_job_id",
    "retry_of_task_id", "requires_inspection", "inspection_required",
    "cancel_requested", "created_at", "started_at", "finished_at",
    "error_code", "error_message",
)


def _h_list_tasks(t: ToolContext, args: dict) -> dict:
    try:
        rows = tasks_service.list_tasks(
            t.db, status=args.get("status"),
            task_type=args.get("task_type"), paper_id=args.get("paper_id"),
            limit=int(args.get("limit", 50)),
            offset=int(args.get("offset", 0)))
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    return {"count": len(rows),
            "tasks": [{k: r.get(k) for k in _TASK_SUMMARY_KEYS} for r in rows]}


def _h_get_task(t: ToolContext, args: dict) -> dict:
    tid = int(args["task_id"])
    try:
        task = tasks_service.get_task(t.db, tid)
        out = {k: task.get(k) for k in _TASK_SUMMARY_KEYS}
        out["task_id"] = task["id"]
        if args.get("include_items", True):
            out["items"] = tasks_service.list_items(t.db, tid)
        if args.get("include_events", False):
            out["events"] = tasks_service.list_events(
                t.db, tid, limit=int(args.get("event_limit", 100)))
        if args.get("include_result", True):
            out["result"] = tasks_service.get_task_result(t.db, tid)
    except tasks_service.TaskNotFound:
        raise ToolError("task_not_found", f"task {tid} not found",
                        status_code=404)
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    return out


def _h_cancel_task(t: ToolContext, args: dict) -> dict:
    tid = int(args["task_id"])
    try:
        res = t.manager.request_cancel(tid)
    except tasks_service.TaskNotFound:
        raise ToolError("task_not_found", f"task {tid} not found",
                        status_code=404)
    except tasks_service.TaskError as e:
        raise _map_task_error(e)
    if not res.get("ok"):
        raise ToolError(
            "task_not_active",
            f"task {tid} is already {res.get('status')}",
            status_code=409, details={"status": res.get("status")})
    return {"task_id": tid, "status": res.get("status"),
            "state": res.get("state"), "immediate": bool(res.get("immediate")),
            "cancelled": bool(res.get("immediate"))}


# ---------------------------------------------------------------- kb ask

def _h_ask_knowledge_base(t: ToolContext, args: dict) -> dict:
    try:
        return ai_service.kb_ask(t.cfg, t.db, args["question"],
                                 max_sources=int(args.get("max_sources", 5)))
    except NotConfigured as e:
        raise ToolError("ai_not_configured", str(e), status_code=501)
    except RemoteError as e:
        raise ToolError("ai_error", str(e), status_code=502)
    except ValueError as e:
        raise ToolError("invalid_arguments", str(e), status_code=422)


# ------------------------------------------------------------- registration

def register_all() -> None:
    from .registry import _TOOLS
    if _TOOLS:
        return
    batch_paper = {"type": "array", "items": {}, "minItems": 1, "maxItems": 1000,
                   "description": "batch items (requires ai_tools.allow_batch_actions)"}

    register(ToolSpec(
        name="search_papers", title="搜索文献",
        description="按关键词、DOI、年份、附件、标签或分组检索文献库。中文短词和片段请传 mode=substring。支持完整 DOI 链接。",
        input_schema=_obj({
            "query": _str(maxLength=400),
            "year": _int(minimum=1000, maximum=3000),
            "has_pdf": _bool(), "has_md": _bool(),
            "tag": _str(maxLength=120),
            "sort": _str(enum=["updated_desc", "year_desc", "year_asc",
                               "title_asc"]),
            "mode": _str(enum=["word", "substring"]),
            "group_id": _int(minimum=1),
            "kind": _str(enum=["article", "thesis", "conference", "other"]),
            "limit": _int(minimum=1, maximum=200),
            "offset": _int(minimum=0, maximum=100000),
        }),
        output_schema=_out({"total": _int(), "count": _int(),
                            "items": {"type": "array"}}, required=("total", "items")),
        read_only=True, cancellable=False, idempotency="optional",
        side_effects=(), external_sources=(), handler=_h_search_papers))

    register(ToolSpec(
        name="get_paper", title="查看文献详情",
        description="按 paper_id 读取文献元数据、作者、标签、文件与 provenance。",
        input_schema=_obj({"paper_id": _int(minimum=1)}, required=("paper_id",)),
        output_schema=_out({"id": _int(), "title": {"type": ["string", "null"]}}),
        read_only=True, cancellable=False, handler=_h_get_paper))

    register(ToolSpec(
        name="get_fulltext", title="读取全文",
        description="读取文献的受管 Markdown/PDF 文本(只按数据库记录解析,不接受任意路径)。",
        input_schema=_obj({
            "paper_id": _int(minimum=1),
            "kind": _str(enum=["md", "pdf"]),
            "max_chars": _int(minimum=100, maximum=50000),
            "cursor": _str(maxLength=512),
        }, required=("paper_id",)),
        output_schema=_out({"paper_id": _int(), "kind": _str(),
                            "text": _str(), "truncated": _bool(),
                            "has_more": _bool(),
                            "next_cursor": {"type": ["string", "null"]},
                            "source": {"type": "object"}}),
        read_only=True, cancellable=False, max_output_chars=310000,
        handler=_h_get_fulltext))

    register(ToolSpec(
        name="import_paper", title="导入文献目录",
        description=("非破坏导入一个目录(只允许 ai_tools.allowed_import_roots / "
                     "library.default_root / 已有导入根内的路径)。原文件不动。"),
        input_schema=_obj({
            "root": _str(minLength=1, maxLength=1000),
            "enrich": _bool(),
            "idempotency_key": _str(maxLength=200),
        }, required=("root",)),
        output_schema=_out({"task_id": _int(), "status": _str(), "reused": _bool(),
                            "papers_count": {"type": ["integer", "null"]},
                            "errors_count": {"type": ["integer", "null"]}}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=True, idempotency="optional",
        side_effects=("db:create_or_update_papers", "files:managed_copy",
                      "task:import_folder"),
        handler=_h_import_paper))

    register(ToolSpec(
        name="download_pdf", title="获取 PDF",
        description="为一篇文献启动获取 PDF 任务(默认链路或指定链路,后台持续)。",
        input_schema=_obj({
            "paper_id": _int(minimum=1),
            "chain": _str(maxLength=60),
            "chains": {"type": "array", "items": _str(maxLength=60),
                       "minItems": 1, "maxItems": 32},
            "convert": _bool(),
            "idempotency_key": _str(maxLength=200),
        }, required=("paper_id",)),
        output_schema=_out({"task_id": _int(), "batch_id": _int(),
                            "status": _str()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=True, idempotency="optional",
        side_effects=("task:acquire", "files:download", "network:acquisition_chain"),
        external_sources=("acquisition_chain", "publisher_websites"),
        handler=_h_download_pdf))

    register(ToolSpec(
        name="convert_pdf", title="转换 PDF 为 Markdown",
        description="为一篇文献启动 MinerU PDF→Markdown 转换任务(后台持续)。",
        input_schema=_obj({
            "paper_id": _int(minimum=1),
            "idempotency_key": _str(maxLength=200),
        }, required=("paper_id",)),
        output_schema=_out({"task_id": _int(), "batch_id": _int(),
                            "status": _str()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=True, idempotency="optional",
        side_effects=("task:convert_md", "files:managed_markdown", "network:mineru"),
        external_sources=("mineru",),
        handler=_h_convert_pdf))

    register(ToolSpec(
        name="update_metadata", title="修改文献元数据",
        description=("修改文献字段(AI 来源,置信度来自配置;manual provenance "
                     "永不被覆盖)。"),
        input_schema=_obj({
            "paper_id": _int(minimum=1),
            "fields": _obj(_FIELD_SCHEMA, additional=False),
        }, required=("paper_id", "fields")),
        output_schema=_out({"changed": {"type": "object"},
                            "source": _str()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=False, idempotency="optional",
        side_effects=("db:update_metadata_fields",),
        handler=_h_update_metadata))

    register(ToolSpec(
        name="merge_papers", title="合并重复文献",
        description="把 drop 论文合并进 keep(可撤销,写入 merge_log 审计)。",
        input_schema=_obj({
            "keep_id": _int(minimum=1),
            "drop_id": _int(minimum=1),
        }, required=("keep_id", "drop_id")),
        output_schema=_out({"merge_log_id": _int(), "kept": _str(),
                            "dropped": _str(), "task_id": _int()}),
        read_only=False, destructive=True, requires_confirmation=True,
        cancellable=False, idempotency="optional",
        side_effects=("db:merge_papers", "db:merge_log", "task:merge"),
        handler=_h_merge_papers))

    register(ToolSpec(
        name="undo_merge", title="撤销合并",
        description="按 merge_log_id 全量撤销一次合并(恢复被合并论文与关联)。",
        input_schema=_obj({"merge_log_id": _int(minimum=1)},
                          required=("merge_log_id",)),
        output_schema=_out({"restored_paper_id": _int(), "task_id": _int()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=False, idempotency="optional",
        side_effects=("db:undo_merge", "task:merge_undo"),
        handler=_h_undo_merge))

    register(ToolSpec(
        name="create_group", title="新建分组",
        description="新建一个手动或智能分组。",
        input_schema=_obj({
            "name": _str(minLength=1, maxLength=120),
            "kind": _str(enum=["manual", "smart"]),
            "criteria": {"type": "object"},
        }, required=("name",)),
        output_schema=_out({"group_id": _int(), "name": _str(),
                            "kind": _str()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=False, idempotency="optional",
        side_effects=("db:create_group",),
        handler=_h_create_group))

    register(ToolSpec(
        name="list_tasks", title="列出任务",
        description="列出持久任务(可按状态/类型/论文过滤)。",
        input_schema=_obj({
            "status": _str(enum=list(tasks_service.TASK_STATUSES)),
            "task_type": _str(maxLength=60),
            "paper_id": _int(minimum=1),
            "limit": _int(minimum=1, maximum=200),
            "offset": _int(minimum=0, maximum=100000),
        }),
        output_schema=_out({"count": _int(), "tasks": {"type": "array"}}),
        read_only=True, cancellable=False, handler=_h_list_tasks))

    register(ToolSpec(
        name="get_task", title="查看任务",
        description="查看单个任务的摘要、条目、事件与结果。",
        input_schema=_obj({
            "task_id": _int(minimum=1),
            "include_items": _bool(),
            "include_events": _bool(),
            "include_result": _bool(),
            "event_limit": _int(minimum=1, maximum=500),
        }, required=("task_id",)),
        output_schema=_out({"task_id": _int(), "status": _str(),
                            "items": {"type": "array"}}),
        read_only=True, cancellable=False, handler=_h_get_task))

    register(ToolSpec(
        name="cancel_task", title="取消任务",
        description="请求取消一个活动任务(队列中立即取消;运行中在检查点停止)。",
        input_schema=_obj({"task_id": _int(minimum=1)}, required=("task_id",)),
        output_schema=_out({"task_id": _int(), "status": _str(),
                            "state": _str()}),
        read_only=False, destructive=False, requires_confirmation=True,
        cancellable=True, idempotency="optional",
        side_effects=("task:cancel_requested",),
        handler=_h_cancel_task))

    register(ToolSpec(
        name="ask_knowledge_base", title="知识库问答",
        description="基于本地全文检索命中片段向配置的 AI 服务提问(只读)。",
        input_schema=_obj({
            "question": _str(minLength=2, maxLength=2000),
            "max_sources": _int(minimum=1, maximum=10),
        }, required=("question",)),
        output_schema=_out({"status": _str(), "content": _str(),
                            "sources": {"type": "array"}}),
        read_only=True, cancellable=False, idempotency="optional",
        side_effects=("db:audit_ai_run",),
        external_sources=("ai_provider",),
        timeout_s=150.0, handler=_h_ask_knowledge_base))


register_all()
