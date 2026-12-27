"""FastAPI application: local literature management REST API (v1 + legacy alias).

Run:  python -m uvicorn lithub.main:app --host 127.0.0.1 --port 8765
or:   python -m lithub serve
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from contextlib import asynccontextmanager

from fastapi import (APIRouter, FastAPI, HTTPException, Query, Request,
                     Response, UploadFile, File)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import importer as imp
from .asset_store import AssetStoreError
from .services import assets as assets_service
from .services import importing as importing_service
from .services import library as library_service
from .services import merge as merge_service
from .services import operations as operations_service
from .services import papers as papers_service
from .services import settings as settings_service
from .services import tasks as tasks_service
from .services import tooling as tooling_service
from .services import ai as ai_service
from .task_manager import resolve_manager
from .ai_tools import service as ai_tools_service
from .ai_tools.errors import ToolError
from .config import Config
from .db import Database
from .mdrender import render_markdown
from .connectors import proxy as proxy_mod   # 按需启停 + PAC(默认直连,名单走代理)
from .connectors.cdp_publishers._base import HumanActionRequested

from . import __version__ as PRODUCT_VERSION
from .api import errors as api_errors
from .api.middleware import ApiGuardMiddleware
from .core import bootstrap as core_bootstrap
from .versions import version_info

#: The single router: mounted at /api/v1 (in OpenAPI) and at /api
#: (include_in_schema=False, thin legacy compatibility).  Both prefixes share
#: the exact same endpoint functions - business logic is never duplicated.
v1_router = APIRouter()


#: Compatibility module globals: they always point at the ONE active
#: AppContext's Config/Database (never a second connection).  They are None
#: after ``import lithub.main`` when no AppContext exists yet; importing this
#: module while a context is already active backfills them from
#: ``current_context()`` (the desktop/serve entry points bootstrap BEFORE
#: importing .main), and lithub.core.bootstrap syncs them on activate/clear.
#: Tests may monkeypatch them like before.
cfg = None
db = None


def _set_context_globals(ctx) -> None:
    """Called by lithub.core.bootstrap when the active AppContext changes."""
    global cfg, db
    if ctx is None or getattr(ctx, "closed", False):
        cfg = None
        db = None
    else:
        cfg = ctx.cfg
        db = ctx.db
        db.smart_cfg = cfg


def _sync_from_current_context() -> None:
    """Backfill cfg/db when this module is imported AFTER bootstrap().

    Entry points such as ``lithub.desktop`` / ``lithub serve`` activate the
    AppContext first and import ``lithub.main`` afterwards; the normal
    activate hook in bootstrap could not see this module in sys.modules at
    that point.  Import-time / create_app refresh closes that ordering gap.
    """
    try:
        ctx = core_bootstrap.current_context()
    except Exception:
        ctx = None
    if ctx is not None and not getattr(ctx, "closed", False):
        _set_context_globals(ctx)


_sync_from_current_context()


# ----------------------------- shared helpers ---------------------------


def _paper_or_404(paper_id: int) -> dict:
    try:
        return papers_service.paper_or_404(db, paper_id)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


def _resolve_file(paper_id: int, kind: str) -> tuple[Path, dict]:
    try:
        return assets_service.resolve_file(cfg, db, paper_id, kind)
    except assets_service.FileNotFound as e:
        raise HTTPException(404, str(e))
    except assets_service.FileUnavailable as e:
        raise HTTPException(410, str(e))


def _paper_detail(paper_id: int) -> dict:
    try:
        return papers_service.get_paper(cfg, db, paper_id)
    except papers_service.PaperNotFound as e:
        raise HTTPException(404, str(e))


# --------------------------- 2.0-b2 task helpers -------------------------


_UNSET = object()


class _TaskStopped(Exception):
    """Raised at a worker checkpoint when cancel/lost/terminal was observed."""

    def __init__(self, reason: str = "stop"):
        super().__init__(reason)
        self.reason = reason


def _task_manager():
    ctx = core_bootstrap.current_context()
    if ctx is not None and not getattr(ctx, "closed", False):
        return ctx.task_manager
    return resolve_manager(cfg=cfg, db=db,
                           root=getattr(cfg, "root", None))


def _task_update(task_id: int, state_mutator, *, item_kwargs: dict | None = None,
                 event_type: str | None = None, event_message: str = "",
                 event_level: str = "info", event_data: Any = None) -> dict:
    """Persist progress state + one task item atomically."""
    def _in_tx(c, row, state, res):
        if item_kwargs:
            try:
                tasks_service.update_item(db, int(task_id), **item_kwargs)
            except Exception:
                pass

    state, _ = tasks_service.mutate_state(
        db, int(task_id), state_mutator, event_type=event_type,
        event_message=event_message, event_level=event_level,
        event_data=event_data, in_tx=_in_tx)
    return state


def _task_finalize_manifest(task_id: int) -> dict:
    try:
        man = tasks_service.write_manifest(db, int(task_id), cfg.root)
        if man.get("ok"):
            tasks_service.add_artifact(
                db, int(task_id), kind="manifest", scope="manifest",
                label="manifest.json", path=man["path"],
                sha256=man["sha256"], size=man["size"])
        return man
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def _task_or_404(ident: int, *, task_type: str | None = None) -> dict:
    """Task-API lookup by ``tasks.id`` (never by legacy batch id)."""
    try:
        task = tasks_service.get_task(db, int(ident))
    except tasks_service.TaskNotFound:
        raise HTTPException(404, f"task {ident} not found")
    if task_type and task.get("task_type") != task_type:
        raise HTTPException(404, f"task {ident} not found")
    return task


def _progress_payload_from_task(task: dict) -> dict:
    """Legacy progress view synthesised from the persistent task row."""
    ident = task.get("legacy_job_id") or task["id"]
    st = dict(task.get("state") or {})
    active = task["status"] in tasks_service.ACTIVE_STATUSES
    out = {
        "batch_id": ident,
        "task_id": task["id"],
        "task_status": task["status"],
        "state": "running" if active else ("interrupted"
                                           if task["status"] == "interrupted"
                                           else "done"),
        "total": int(st.get("total") or 0),
        "done": int(st.get("done") or 0),
        "current": st.get("current"),
        "items": dict(st.get("items") or {}),
        "results": list(st.get("results") or []),
        "cancelled": bool(st.get("cancelled") or task.get("cancel_requested")
                          or task["status"] == "cancelled"),
        "interrupted": task["status"] == "interrupted",
        "inspection_required": bool(task.get("inspection_required")),
    }
    for key in ("chain", "sources", "rejected", "unstarted", "error",
                "detail", "pending", "pending_domain", "skipped",
                "unsupported_seen", "action_required"):
        if key in st:
            out[key] = st[key]
    return out


# ----------------------------- papers API ------------------------------


@v1_router.get("/stats")
def stats() -> dict:
    return papers_service.stats(db)


@v1_router.get("/papers")
def list_papers(query: str = "", year: int | None = None,
                has_pdf: bool | None = None, has_md: bool | None = None,
                tag: str = "", sort: str = "updated_desc",
                mode: str = Query("word", pattern="^(word|substring)$"),
                group_id: int | None = None,
                kind: str = Query(None,
                                  pattern="^(article|thesis|conference|other)$")
                ) -> list[dict]:
    """mode=word -> FTS word search (default); mode=substring -> trigram
    substring search (Chinese 子串). The frontend auto-picks substring for
    CJK queries. group_id filters to a manual OR smart group (dynamic)."""
    return papers_service.search(
        db, query=query, year=year, has_pdf=has_pdf, has_md=has_md,
        tag=tag, sort=sort, mode=mode, group_id=group_id, kind=kind)


@v1_router.get("/papers/{paper_id}")
def get_paper(paper_id: int) -> dict:
    return _paper_detail(paper_id)


EDITABLE = {"title", "year", "journal", "volume", "issue", "pages", "doi",
            "abstract", "keywords", "notes", "authors", "kind"}


@v1_router.patch("/papers/{paper_id}")
def edit_paper(paper_id: int, body: dict[str, Any]) -> dict:
    try:
        return papers_service.edit_paper(db, paper_id, body)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")
    except papers_service.PaperConflict as e:
        raise HTTPException(
            409, detail={"code": "PAPER_CHANGED", "message": str(e),
                         "expected_revision": e.expected,
                         "actual_revision": e.actual})


@v1_router.post("/papers/{paper_id}/tags")
def add_tag(paper_id: int, body: dict[str, str]) -> dict:
    try:
        papers_service.add_tag(db, paper_id, body.get("name", ""))
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")
    return {"ok": True}


@v1_router.delete("/papers/{paper_id}/tags")
def remove_tag(paper_id: int, name: str) -> dict:
    try:
        papers_service.remove_tag(db, paper_id, name)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")
    return {"ok": True}


def _delete_paper(paper_id: int, delete_managed: bool) -> dict:
    try:
        return papers_service.delete_paper(cfg, db, paper_id, delete_managed)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


@v1_router.delete("/papers/{paper_id}")
def delete_paper(paper_id: int,
                 delete_managed: bool = Query(False)) -> dict:
    """Remove the DB record; optionally also delete the paper's MANAGED
    attachment copies (data/library/ only - originals never touched)."""
    return _delete_paper(paper_id, delete_managed)


class BatchDeleteBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    delete_managed: bool = False


@v1_router.post("/papers/delete-batch")
def delete_paper_batch(body: BatchDeleteBody) -> dict:
    results = []
    for pid in body.paper_ids:
        try:
            results.append({"paper_id": pid,
                            **_delete_paper(pid, body.delete_managed)})
        except HTTPException as e:
            results.append({"paper_id": pid, "error": e.detail})
    return {"results": results}


# ------------------------- content endpoints ---------------------------

@v1_router.get("/papers/{paper_id}/markdown")
def paper_markdown(paper_id: int, request: Request) -> dict:
    p, _ = _resolve_file(paper_id, "md")
    html = render_markdown(p.read_text(encoding="utf-8", errors="replace"), paper_id)
    if request.url.path.startswith("/api/v1/"):
        html = html.replace('src="/api/papers/', 'src="/api/v1/papers/')
    return {"paper_id": paper_id, "html": html}


@v1_router.get("/papers/{paper_id}/reading")
def reading_get(request: Request, paper_id: int) -> dict:
    from .services.reading import get_reading
    _require_owner(request)
    try:
        return get_reading(db, cfg, paper_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@v1_router.get("/papers/{paper_id}/reading/versions/{digest}")
def reading_version(request: Request, paper_id: int, digest: str) -> Response:
    from .services.reading_history import version_bytes
    _require_owner(request)
    data = version_bytes(db, cfg, paper_id, digest)
    if data is None:
        raise HTTPException(404, "原版 PDF 未保留、已变更或暂时无法访问")
    return Response(content=data, media_type="application/pdf",
                    headers={"Cache-Control": "no-store", "Content-Disposition": "attachment"})


@v1_router.post("/papers/{paper_id}/reading")
def reading_save(request: Request, paper_id: int, body: dict) -> dict:
    from .services.reading import save_reading
    _require_owner(request)
    try:
        return save_reading(db, cfg, paper_id, body)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@v1_router.get("/papers/{paper_id}/pdf")
def paper_pdf(paper_id: int) -> FileResponse:
    p, _ = _resolve_file(paper_id, "pdf")
    # inline preview (phase-5 user feedback): never trigger a download
    return FileResponse(p, media_type="application/pdf",
                        filename="paper.pdf",
                        content_disposition_type="inline")


@v1_router.get("/papers/{paper_id}/images/{name}")
def paper_image(paper_id: int, name: str) -> FileResponse:
    if "/" in name or "\\" in name or ".." in name or not name:
        raise HTTPException(400, "invalid image name")
    p = None
    if db.is_v2:
        from . import pathnorm
        from .asset_store import AssetStore
        try:
            req_rel = pathnorm.normalize_rel_path(f"images/{name}",
                                                   label="image name")
            req_key = pathnorm.path_key(req_rel)
        except pathnorm.PathValidationError as e:
            raise HTTPException(400, str(e))
        store = AssetStore(cfg, db)
        rows = db._conn.execute(
            "SELECT ac.relative_path, a.* FROM asset_components ac "
            "JOIN paper_assets pa ON pa.asset_id=ac.parent_asset_id "
            "JOIN assets a ON a.asset_id=ac.child_asset_id "
            "WHERE pa.paper_id=? AND pa.status<>'superseded' "
            "AND a.kind='image' ORDER BY ac.ordinal, ac.relative_path",
            (paper_id,)).fetchall()
        candidate_assets = []
        for r in rows:
            try:
                if pathnorm.path_key(pathnorm.normalize_rel_path(r["relative_path"])) == req_key:
                    candidate_assets.append(dict(r))
            except Exception:
                continue
        # fall back to explicit image links (legacy and compatibility links)
        if not candidate_assets:
            for r in db._conn.execute(
                    "SELECT pa.rel_path, a.* FROM paper_assets pa "
                    "JOIN assets a ON a.asset_id=pa.asset_id "
                    "WHERE pa.paper_id=? AND pa.status<>'superseded' "
                    "AND a.kind='image'", (paper_id,)).fetchall():
                try:
                    if pathnorm.path_key(pathnorm.normalize_rel_path(r["rel_path"])) == req_key:
                        candidate_assets.append(dict(r))
                except Exception:
                    continue
        for cand in candidate_assets:
            resolved = store.resolve_asset_path(cand)
            if resolved and resolved.is_file():
                p = resolved
                break
        if p is None:
            # legacy query compatibility for migrated images without links
            row = db._conn.execute(
                "SELECT path FROM files WHERE paper_id=? AND kind='image' "
                "AND rel_path=?", (paper_id, f"images/{name}")).fetchone()
            if row and row["path"]:
                for c in (cfg.map_path(row["path"]), Path(row["path"])):
                    if c.is_file():
                        p = c
                        break
        if p is None:
            if not candidate_assets:
                raise HTTPException(404, "image not found for this paper")
            raise HTTPException(410, "image file no longer exists "
                                     "(asset/ mapped/ raw paths tried)")
    else:
        row = db._conn.execute(
            "SELECT path, managed, rel_path FROM files WHERE paper_id=? AND kind='image' "
            "AND rel_path=?", (paper_id, f"images/{name}")).fetchone()
        if not row:
            raise HTTPException(404, "image not found for this paper")
        # phase-7b: title-named managed first, then mapped, then raw
        _cands = [cfg.map_path(row["path"]), Path(row["path"])]
        p = next((c for c in _cands if c.is_file()), None)
        if p is None:
            raise HTTPException(410, "image file no longer exists "
                                     "(tried managed/mapped/raw paths)")
    suffix = p.suffix.lower()
    media = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
             "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp"}.get(
                 suffix.lstrip("."), "application/octet-stream")
    return FileResponse(p, media_type=media)


@v1_router.get("/papers/{paper_id}/export")
def export_paper(paper_id: int) -> dict:
    """metadata.json export (export format only - not the source of truth)."""
    return _paper_detail(paper_id)


# ----------------------------- workflows --------------------------------

@v1_router.post("/import")
def run_import(body: dict[str, Any]) -> dict:
    root = body.get("root", "").strip()
    if not root:
        raise HTTPException(400, "root is required")
    if not Path(root).is_dir():
        raise HTTPException(400, f"not a directory: {root}")
    enrich = bool(body.get("enrich", cfg.get("import_defaults.enrich", True)))
    ikey = body.get("idempotency_key")
    try:
        _task, rdict = operations_service.run_import_folder(
            cfg, db, _task_manager(), root, enrich,
            idempotency_key=(str(ikey) if ikey else None), created_by="api")
    except ValueError as e:
        raise HTTPException(400, str(e))
    return rdict


@v1_router.post("/enrich/smart/{paper_id}")
def enrich_smart(paper_id: int) -> dict:
    """智能补齐（Elsevier Scopus 按标题补缺 + Markdown 交 AI 补缺）。"""
    try:
        return importing_service.enrich_smart(cfg, db, paper_id)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


@v1_router.post("/enrich/{paper_id:int}")
def enrich_paper(paper_id: int) -> dict:
    try:
        return importing_service.enrich_paper(cfg, db, paper_id)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


class ExternalSearchRequest(BaseModel):
    """Search request - the frontend sends numeric start/count, so the schema
    must accept ints (a dict[str, str] body turned exactly that into HTTP 422)."""
    query: str = Field(min_length=1, max_length=400)
    start: int = Field(default=0, ge=0, le=10000)
    count: int = Field(default=10, ge=1, le=100)


@v1_router.post("/search/external")
def external_search(body: ExternalSearchRequest) -> dict:
    """Elsevier Scopus search - real connector; honest error when no API key.
    Phase-7b: auto-creates a search group '在线检索-{query}' with results."""
    from .connectors import elsevier
    query = body.query.strip()
    if not query:
        raise HTTPException(422, "query must not be blank")
    try:
        key_file = cfg.resolve_data_path(cfg.get("connectors.elsevier.api_key_file"))
        result = elsevier.scopus_search(query, key_file,
                                        start=body.start, count=body.count)
        # phase-7b: persist results + auto-create search group
        _save_search_results(query, result)
        return result
    except Exception as e:
        msg = str(e)
        status = 501 if "not configured" in msg.lower() else 502
        job_id = db.create_job("search_external", None,
                               "not_configured" if status == 501 else "error", msg)
        raise HTTPException(status, f"{msg} (job #{job_id})")


def _save_search_results(query: str, result: dict) -> None:
    """Persist search results as a search group (criteria includes the query
    and DOIs for matching). NoteExpress-style 'online search results'."""
    import re as _re
    group_name = f"在线检索-{query[:30]}"
    # check if group already exists (reuse)
    existing = db._conn.execute(
        "SELECT id FROM groups WHERE name=?", (group_name,)).fetchone()
    if existing:
        gid = int(existing["id"])
    else:
        gid = db.create_group(group_name, "search", {})
    # store DOIs in the group criteria for display (not a smart filter)
    dois = [e.get("doi") for e in result.get("entries", []) if e.get("doi")]
    with db.tx() as c:
        c.execute("UPDATE groups SET criteria=? WHERE id=?",
                  (json.dumps({"query": query, "dois": dois},
                              ensure_ascii=False), gid))


@v1_router.post("/search-group/{group_id}/move")
def search_group_move(group_id: int, body: dict[str, Any]) -> dict:
    """Move selected papers from a search group to a user's manual group.
    NoteExpress-style: select → move to my folder."""
    target_group_id = body.get("target_group_id")
    paper_dois = body.get("dois", [])
    if not target_group_id or not paper_dois:
        raise HTTPException(422, "target_group_id and dois required")
    # find papers by DOI
    moved = []
    for doi in paper_dois:
        prow = db._conn.execute(
            "SELECT id FROM papers WHERE doi_normalized=?",
            (doi.lower(),)).fetchone()
        if prow:
            db.group_add_papers(int(target_group_id), [int(prow["id"])])
            moved.append(doi)
    # remove from search group (move semantics)
    if body.get("move", True):
        for doi in paper_dois:
            prow = db._conn.execute(
                "SELECT id FROM papers WHERE doi_normalized=?",
                (doi.lower(),)).fetchone()
            if prow:
                db.group_remove_papers(group_id, [int(prow["id"])])
    db.create_job("search_group_move", None, "done",
                  f"moved={len(moved)} from={group_id} to={target_group_id}")
    return {"moved": len(moved), "dois": moved}


@v1_router.post("/import/elsevier")
def import_elsevier(body: dict[str, Any]) -> dict:
    """Import selected Scopus results as papers (source='elsevier', conf 0.95).

    Optionally fetches the ScienceDirect abstract per DOI (real API call when
    an API key is configured; honestly reported otherwise). Duplicate DOIs
    already in the library are skipped and reported, not overwritten.
    """
    from .connectors import elsevier
    entries = body.get("entries") or []
    if not entries:
        raise HTTPException(400, "entries[] is required")
    fetch_abstract = bool(body.get("fetch_abstract", True))
    group_id = body.get("group_id")   # search group to attach results to
    if group_id and not db.group_row(int(group_id)):
        raise HTTPException(404, f"group {group_id} not found")
    key_file = cfg.resolve_data_path(cfg.get("connectors.elsevier.api_key_file"))
    result = {"imported": [], "skipped": [], "errors": []}
    manager = _task_manager()
    ikey = body.get("idempotency_key")
    task, reused = tasks_service.create_task(
        db, task_type="import_elsevier",
        params={"entries": entries, "fetch_abstract": fetch_abstract,
                "group_id": group_id},
        items=[{"item_key": f"entry:{i}", "item_type": "entry"}
               for i in range(len(entries))],
        idempotency_key=(str(ikey) if ikey else None), created_by="api",
        check_paper_conflict=False)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES:
        stored = dict(task.get("result") or {})
        # Replay must match the first call's response shape (lists of entry
        # dicts), not the compact count summary stored alongside it.  Older
        # rows kept only imported_items/skipped_items.
        if isinstance(stored.get("response"), dict):
            resp = stored["response"]
            return {"imported": list(resp.get("imported") or []),
                    "skipped": list(resp.get("skipped") or []),
                    "errors": list(resp.get("errors") or [])}
        if "imported_items" in stored or "skipped_items" in stored:
            return {"imported": list(stored.get("imported_items") or []),
                    "skipped": list(stored.get("skipped_items") or []),
                    "errors": list(stored.get("errors_items") or [])}
        if isinstance(stored.get("imported"), list) or isinstance(
                stored.get("skipped"), list):
            return stored
    started = tasks_service.start_task(db, tid, manager.boot_id)
    entry_states: list[dict] = []

    def _attach(pid: int) -> None:
        if group_id:
            db.group_add_papers(int(group_id), [pid])

    try:
        for idx_e, e in enumerate(entries):
            doi = (e.get("doi") or "").strip()
            title = (e.get("title") or "").strip()
            if not title:
                result["errors"].append({"title": title, "detail": "entry has no title"})
                entry_states.append({"i": idx_e, "status": "failed",
                                     "outcome": "error", "reason": "entry has no title"})
                continue
            if doi:
                dup = db._conn.execute(
                    "SELECT id FROM papers WHERE doi_normalized=?",
                    (doi.lower(),)).fetchone()
                if dup:
                    _attach(int(dup["id"]))
                    result["skipped"].append({"title": title, "doi": doi,
                                              "detail": "doi already in library"})
                    entry_states.append({"i": idx_e, "status": "succeeded",
                                         "outcome": "skipped",
                                         "paper_id": int(dup["id"]),
                                         "reason": "doi already in library"})
                    continue
            paper_id, created = db.upsert_paper(
                f"scopus/{doi or title[:60]}", import_root="elsevier-api")
            if not created:
                _attach(paper_id)
                result["skipped"].append({"title": title, "doi": doi,
                                          "detail": "already imported"})
                entry_states.append({"i": idx_e, "status": "succeeded",
                                     "outcome": "skipped", "paper_id": paper_id,
                                     "reason": "already imported"})
                continue
            db.set_field(paper_id, "title", title, "elsevier", 0.95)
            if doi:
                db.set_field(paper_id, "doi", doi, "elsevier", 0.95)
            authors = e.get("authors") or []
            if doi and len(authors) < 2:
                # scopus_search's dc:creator is only the FIRST author; ask the
                # abstract record for the whole list before writing authors at
                # 0.95 (2026-11-10: a truncated-but-confident list blocked every
                # later correction on 478 papers)
                try:
                    fuller = elsevier.article_authors(doi, key_file)
                    if len(fuller) > len(authors):
                        authors = fuller
                except Exception:
                    pass
            if authors:
                db.set_field(paper_id, "authors", authors, "elsevier", 0.95)
            if e.get("journal"):
                db.set_field(paper_id, "journal", e["journal"], "elsevier", 0.95)
            if e.get("year"):
                db.set_field(paper_id, "year", int(e["year"]), "elsevier", 0.95)
            entry_err = ""
            if fetch_abstract and doi:
                try:
                    abstract = elsevier.article_abstract(doi, key_file)
                    if abstract:
                        db.set_field(paper_id, "abstract", abstract.strip(), "elsevier", 0.9)
                except Exception as ex:
                    entry_err = f"abstract fetch: {ex}"
                    result["errors"].append({"title": title,
                                             "detail": entry_err})
            db.reindex_fts(paper_id)
            db.set_status(paper_id)
            _attach(paper_id)
            result["imported"].append({"paper_id": paper_id, "title": title, "doi": doi})
            entry_states.append({"i": idx_e, "status": "succeeded",
                                 "outcome": "imported",
                                 "paper_id": paper_id, "reason": entry_err})
    except Exception as e:
        try:
            tasks_service.finish_task(
                db, tid, "failed", result={"error": f"{type(e).__name__}: {e}"},
                worker_id=manager.boot_id, error_code="IMPORT_ELSEVIER_FAILED",
                error_message=f"{type(e).__name__}: {e}")
        except Exception:
            pass
        raise
    if started.get("started"):
        for st_e in entry_states:
            try:
                tasks_service.update_item(
                    db, tid, item_key=f"entry:{st_e['i']}",
                    status=st_e["status"], outcome=st_e["outcome"],
                    reason=st_e.get("reason", ""),
                    result=st_e if st_e["status"] == "succeeded" else None,
                    finished=True,
                    event_type="item_succeeded" if st_e["status"] == "succeeded"
                    else "item_failed",
                    event_message=f"entry {st_e['i']}: {st_e['outcome']}",
                    event_level="info" if st_e["status"] == "succeeded" else "warn")
                if st_e.get("paper_id"):
                    with db.tx() as c:
                        c.execute("UPDATE task_items SET paper_id=?, active=0 "
                                  "WHERE task_id=? AND item_key=?",
                                  (int(st_e["paper_id"]), tid,
                                   f"entry:{st_e['i']}"))
            except Exception:
                pass
        items_now = tasks_service.list_items(db, tid)
        final_status = tasks_service.derive_terminal_status(items_now)
        tasks_service.finish_task(
            db, tid, final_status,
            result={"imported": len(result["imported"]),
                    "skipped": len(result["skipped"]),
                    "errors": len(result["errors"]),
                    "imported_items": result["imported"],
                    "skipped_items": result["skipped"],
                    "errors_items": result["errors"],
                    "response": {"imported": result["imported"],
                                 "skipped": result["skipped"],
                                 "errors": result["errors"]}},
            worker_id=manager.boot_id,
            event_message=f"import_elsevier: imported={len(result['imported'])} "
                          f"skipped={len(result['skipped'])} errors={len(result['errors'])}")
        try:
            _task_finalize_manifest(tid)
        except Exception:
            pass
    db.create_job("import_elsevier", None, "done",
                  f"imported={len(result['imported'])} skipped={len(result['skipped'])} "
                  f"errors={len(result['errors'])} group={group_id or '-'}")
    return result


def _try_open_access(doi: str) -> dict:
    """OA-first strategy: Unpaywall when configured; otherwise OpenAlex
    best_oa (keyless). Both are honest lookups - failure returns is_oa=False."""
    from .connectors import unpaywall, openalex
    try:
        info = unpaywall.best_oa_location(
            doi, cfg.resolve_data_path(cfg.get("connectors.unpaywall.email_file")))
        if info.get("is_oa") and info.get("oa_url"):
            return info
    except Exception:
        pass
    try:
        cand = openalex.get_by_doi(doi, mailto=cfg.get("connectors.openalex.mailto"))
        if cand and cand.get("is_oa"):
            urls = list(cand.get("pdf_urls") or [])
            if cand.get("oa_url") and cand["oa_url"] not in urls:
                urls.append(cand["oa_url"])   # last resort: landing page
            if urls:
                # caller expects oa_url; keep oa_urls for downstream display
                return {"is_oa": True, "oa_url": urls[0], "oa_urls": urls,
                        "via_openalex": True}
    except Exception:
        pass
    return {"is_oa": False, "note": "no OA location found (unpaywall/openalex)"}


def _download_http(url: str, dest: Path) -> Path:
    """Plain-HTTP OA fetch, with magic-byte AND completeness checks.

    An OA "url" from OpenAlex/Unpaywall is frequently the LANDING page, and
    an aborted transfer is not a pdf either - both used to be written to
    disk and marked pdf_status=available (live 2026-09-17: paper #282's OA
    url was a doi.org landing page, 96 KB of HTML stored as the paper and
    every later MinerU run failed). Raising here lets the caller fall back
    to the CDP path."""
    import requests
    from .connectors.cdp import CdpDownloader
    with requests.get(url, stream=True, timeout=120,
                      headers={"User-Agent": "LiteratureHub/0.1"}) as r:
        r.raise_for_status()
        first = next(r.iter_content(8192), b"")
        if not first.startswith(b"%PDF"):
            raise ValueError(
                f"OA url is not a pdf (content-type={r.headers.get('content-type')})")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as f:
            f.write(first)
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
    if not CdpDownloader._pdf_is_complete(dest):
        size = dest.stat().st_size if dest.exists() else 0
        try:
            dest.unlink()          # never leave a truncated file behind
        except OSError:
            pass
        raise ValueError(f"incomplete OA pdf ({size}b, no %%EOF trailer)")
    return dest


@v1_router.post("/download/{paper_id}")
def download_pdf(paper_id: int) -> dict:
    """OA-first, then dedicated-Chrome CDP. Honest statuses, never fake success.
    Schema v2 lands through AssetStore at data/library/{asset_id}.pdf; legacy
    v1 databases keep the phase-8 title-named mirror path."""
    from . import managed_v2 as mv2
    from .connectors import cdp as cdp_mod
    row = _paper_or_404(paper_id)
    if (blocked := _keep_existing_pdf(row)):
        _guard_unchecked(blocked)
        return {"status": "already_available",
                "note": "PDF already indexed; nothing to do"}
    doi = row.get("doi") or ""
    if not doi:
        job_id = db.create_job("download_pdf", paper_id, "error", "no doi for this paper")
        raise HTTPException(400, f"no doi for this paper (job #{job_id})")

    # ---- 1) open access first (no browser, no wall) ----
    oa = _try_open_access(doi)
    if oa.get("is_oa"):
        try:
            scratch = cfg.root / "data" / "downloads" / row["folder"]
            tmp = scratch / "paper.pdf"
            _download_http(oa["oa_url"], tmp)
            if db.is_v2:
                from .asset_store import AssetStore
                import uuid as _uuid
                store = AssetStore(cfg, db)
                r = store.redownload(
                    paper_id=paper_id, source_path=tmp,
                    source_ref=f"oa:{oa['oa_url']}",
                    idempotency_key=f"download-oa:{paper_id}:{_uuid.uuid4().hex}",
                    caller_id="download-api")
                final = Path(str(r.get("origin_path") or r["path"]))
            else:
                final = mv2.land_pdf(cfg, db, paper_id, tmp)   # -> {title}.pdf
                db.upsert_file(paper_id, "pdf", final, final.name,
                               imp.sha256_of(final), final.stat().st_size, "")
                db.set_status(paper_id, pdf_status="available")
            job_id = db.create_job("download_pdf", paper_id, "done",
                                   f"via open access: {oa['oa_url']}")
            return {"status": "downloaded", "via": "open_access",
                    "url": oa["oa_url"], "pdf_path": str(final), "job_id": job_id}
        except Exception as e:
            db.create_job("download_pdf", paper_id, "error",
                          f"oa download failed, falling back to cdp: {e}")

    # ---- 2) dedicated-Chrome CDP with human verification support ----
    downloader = None
    proxy_handle = None
    keep_open = False
    try:
        # 代理按需启停:起 Chrome 之前先确保可连(实测 2026-09-17)
        proxy_handle = proxy_mod.ensure_proxy(cfg)
        downloader = cdp_mod.CdpDownloader(
            cfg.get("connectors.cdp.chrome_path"),
            cfg.resolve_data_path(
                cfg.get("connectors.cdp.user_data_dir", "data/cdp_profile")),
            int(cfg.get("connectors.cdp.debug_port", 9222)),
            cfg.get("connectors.cdp.proxy"),
            proxy_mod.pac_url(cfg),
            blocked_domains=cfg.get("connectors.cdp.unobtainable_domains") or [],
            doi_url_overrides=cfg.get(
                "connectors.cdp.doi_url_overrides") or {})
        downloader.start()
        out = cfg.root / "data" / "downloads" / f"p{paper_id}"
        result = downloader.download_via_doi(doi, out,
                                             expect_title=row["title"] or "")
        if result.get("status") == "downloaded":
            if db.is_v2:
                from .asset_store import AssetStore
                import uuid as _uuid
                store = AssetStore(cfg, db)
                rr = store.redownload(
                    paper_id=paper_id,
                    source_path=Path(result["pdf_path"]),
                    source_ref=f"cdp:{doi}",
                    idempotency_key=f"download-cdp:{paper_id}:{_uuid.uuid4().hex}",
                    caller_id="download-api")
                final = Path(str(rr.get("origin_path") or rr["path"]))
            else:
                final = mv2.land_pdf(cfg, db, paper_id, Path(result["pdf_path"]))
                db.upsert_file(paper_id, "pdf", final, final.name,
                               imp.sha256_of(final), final.stat().st_size, "")
                db.set_status(paper_id, pdf_status="available")
            result["pdf_path"] = str(final)
        # on verification_required the dedicated chrome stays OPEN so the user
        # can finish the human check; only close it in every other case
        keep_open = bool(result.get("keep_chrome_open"))
        if not keep_open:
            downloader.stop()
        job_id = db.create_job("download_pdf", paper_id, result["status"],
                               json.dumps(result, ensure_ascii=False)[:500])
        result["job_id"] = job_id
        return result
    except Exception as e:
        msg = str(e)
        status = 501 if "not configured" in msg.lower() else 502
        job_id = db.create_job("download_pdf", paper_id,
                               "not_configured" if status == 501 else "error", msg)
        raise HTTPException(status, f"{msg} (job #{job_id})")
    finally:
        # 保留 Chrome 等人工验证时必须让代理活着,否则那个窗口连不上;
        # 其余情况只关本项目启动的代理进程
        if not keep_open:
            proxy_mod.release_proxy(proxy_handle)


class ConvertBatchBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=50)
    idempotency_key: str | None = None


def wait_all_batches(timeout: float = 30.0) -> None:
    """Join all background workers (persistent tasks; runtime threads live in
    the AppContext TaskManager).  Tests call this before closing the shared
    sqlite connection."""
    import time as _t
    deadline = _t.time() + timeout
    try:
        mgr = _task_manager()
        mgr.wait_all(max(0.05, deadline - _t.time()))
    except Exception:
        pass


def _make_convert_state(pids: list[int]) -> dict:
    return {"total": len(pids), "done": 0, "current": None,
            "items": {str(pid): "queued" for pid in pids},
            "state": "running", "results": [], "cancelled": False}


def _create_convert_task(pids: list[int], *, idempotency_key: str | None = None,
                         legacy_job: bool = True, created_by: str = "api"
                         ) -> tuple[dict, bool, dict]:
    st = _make_convert_state(pids)
    job = ({"kind": "batch_convert", "status": "running",
            "detail": f"total={len(pids)} done=0", "state": st}
           if legacy_job else {"kind": "convert_md", "status": "running",
                               "detail": f"total={len(pids)} done=0",
                               "state": st})
    task, reused = tasks_service.create_task(
        db, task_type="convert_md", params={"paper_ids": pids},
        items=[{"item_key": str(pid), "paper_id": pid, "item_type": "paper"}
               for pid in pids],
        idempotency_key=idempotency_key, created_by=created_by,
        legacy_job=job)
    return task, reused, st


def _start_convert_task_batch(paper_ids: list[int], *,
                              idempotency_key: str | None = None,
                              created_by: str = "api") -> dict:
    pids = list(dict.fromkeys(int(p) for p in paper_ids))
    task, reused, _st = _create_convert_task(
        pids, idempotency_key=idempotency_key, legacy_job=True,
        created_by=created_by)
    task_id = int(task["id"])
    batch_id = task.get("legacy_job_id") or task_id
    if reused:
        prog = _progress_payload_from_task(task)
        return {"batch_id": batch_id, "results": prog.get("results", []),
                "task_id": task_id, "reused": True, "state": task["status"]}
    manager = _task_manager()
    manager.spawn(task_id, _run_convert_task,
                  args=(task_id, batch_id, pids, manager),
                  name=f"convert-{batch_id}")
    return {"batch_id": batch_id, "results": [], "task_id": task_id}


@v1_router.post("/convert/batch")          # static path BEFORE the param route
def convert_batch(body: ConvertBatchBody) -> dict:
    """Server-side batch PDF->MD conversion in a background worker; state is
    persisted as a ``convert_md`` task (poll /api/batch-progress/{id} or the
    v1 task API)."""
    return _start_convert_task_batch(
        body.paper_ids, idempotency_key=body.idempotency_key, created_by="api")


def _invoke_convert_one(paper_id: int, checkpoint=None) -> dict:
    """Call _convert_one with the checkpoint kwarg; tolerate 1-arg test stubs."""
    try:
        return _convert_one(paper_id, checkpoint=checkpoint)
    except TypeError as e:
        msg = str(e)
        if "checkpoint" in msg and "unexpected keyword" in msg:
            return _convert_one(paper_id)
        raise


def _run_convert_task(task_id: int, batch_id: int, pids: list[int],
                      manager) -> None:
    started = tasks_service.start_task(db, int(task_id), manager.boot_id)
    if not started.get("started"):
        return
    aborted = False
    cancelled = False
    try:
        for idx, pid in enumerate(pids):
            cp = manager.checkpoint(int(task_id))
            if cp.get("stop"):
                if cp.get("reason") in ("terminal", "lost", "missing"):
                    aborted = True
                    return
                cancelled = True
                _cancel_remaining_convert(task_id, pids[idx:])
                break

            def _start_mut(state, _pid=pid):
                state["current"] = _pid
                state.setdefault("items", {})[str(_pid)] = "converting"

            _task_update(task_id, _start_mut,
                         item_kwargs={"item_key": str(pid),
                                      "status": "running",
                                      "outcome": "converting",
                                      "started": True},
                         event_type="item_started",
                         event_message=f"converting paper {pid}")

            def _checkpoint(_tid=task_id):
                c = manager.checkpoint(int(_tid))
                if c.get("stop"):
                    raise _TaskStopped(c.get("reason") or "stop")

            try:
                r = _invoke_convert_one(pid, _checkpoint)
                status = r.get("status", "done")
                res_entry = {"paper_id": pid, **r}

                def _ok_mut(state, _pid=pid, _status=status, _res=res_entry):
                    state.setdefault("results", []).append(_res)
                    state.setdefault("items", {})[str(_pid)] = _status
                    if _status != "error":
                        state["done"] = int(state.get("done") or 0) + 1
                    state["current"] = None

                _task_update(task_id, _ok_mut,
                             item_kwargs={"item_key": str(pid),
                                          "status": "succeeded",
                                          "outcome": status, "result": r,
                                          "finished": True},
                             event_type="item_succeeded",
                             event_message=f"paper {pid}: {status}")
                md_path_out = r.get("md_path")
                if md_path_out and Path(str(md_path_out)).is_file():
                    try:
                        tasks_service.add_artifact(
                            db, int(task_id), kind="md", scope="final_asset",
                            label=Path(str(md_path_out)).name,
                            path=Path(str(md_path_out)), paper_id=pid)
                    except Exception:
                        pass
            except _TaskStopped as stop:
                reason = stop.reason
                if reason in ("terminal", "lost", "missing"):
                    aborted = True
                    return
                cancelled = True
                def _stop_mut(state, _pid=pid):
                    state.setdefault("results", []).append(
                        {"paper_id": _pid, "status": "cancelled",
                         "detail": "cancelled by user"})
                    state.setdefault("items", {})[str(_pid)] = "cancelled"
                    state["current"] = None
                _task_update(task_id, _stop_mut,
                             item_kwargs={"item_key": str(pid),
                                          "status": "cancelled",
                                          "outcome": "cancelled",
                                          "reason": "cancelled by user",
                                          "finished": True},
                             event_type="item_cancelled",
                             event_message=f"paper {pid}: cancelled",
                             event_level="warn")
                _cancel_remaining_convert(task_id, pids[idx + 1:])
                break
            except HTTPException as e:
                detail = str(e.detail)[:150]
                status_code = e.status_code
                _record_convert_failure(task_id, pid, detail, status_code)
            except Exception as e:
                _record_convert_failure(task_id, pid,
                                        f"{type(e).__name__}: {e}", 502)
            done = int(tasks_service.get_task(db, int(task_id))["state"]
                       .get("done") or 0)
            try:
                with db.tx() as c:
                    c.execute("UPDATE jobs SET detail=? WHERE id=?",
                              (f"total={len(pids)} done={done}", batch_id))
            except Exception:
                pass
    except Exception as e:
        try:
            tasks_service.append_event(db, int(task_id), "task_error",
                                       f"convert worker error: {type(e).__name__}: {e}",
                                       level="error")
        except Exception:
            pass
    finally:
        if aborted:
            return
        task_now = tasks_service.get_task(db, int(task_id))
        if task_now["status"] in tasks_service.TERMINAL_STATUSES:
            return
        state_now = dict(task_now.get("state") or {})
        state_now["current"] = None
        state_now["state"] = "done"
        cancelled = cancelled or bool(task_now.get("cancel_requested")) \
            or task_now["status"] == "cancelled"
        try:
            tasks_service.update_state(db, int(task_id), state_now, merge=False)
        except Exception:
            pass
        items = tasks_service.list_items(db, int(task_id))
        if cancelled:
            final_status = "cancelled"
            code, msg = "", ""
        else:
            final_status = tasks_service.derive_terminal_status(items)
            code, msg = "", ""
        results = list(state_now.get("results") or [])
        result = {
            "total": int(state_now.get("total") or len(pids)),
            "done": int(state_now.get("done") or 0),
            "cancelled": cancelled,
            "converted": sum(1 for r in results
                             if r.get("status") not in ("error", "cancelled")),
            "failed": sum(1 for r in results if r.get("status") == "error"),
            "results": results,
        }
        fin = tasks_service.finish_task(
            db, int(task_id), final_status, result=result,
            worker_id=manager.boot_id, error_code=code, error_message=msg,
            cancelled=cancelled,
            event_level="info" if final_status in ("succeeded", "cancelled") else "warn",
            sync_job_status="done",
            sync_job_detail=f"total={len(pids)} done={result['done']}")
        if fin.get("ok"):
            _task_finalize_manifest(task_id)


def _cancel_remaining_convert(task_id: int, pids: list[int]) -> None:
    def _mut(state):
        state["current"] = None
        for pid in pids:
            state.setdefault("results", []).append(
                {"paper_id": pid, "status": "cancelled",
                 "detail": "cancelled before start"})
            state.setdefault("items", {})[str(pid)] = "cancelled"
    _task_update(task_id, _mut)
    for pid in pids:
        try:
            tasks_service.update_item(
                db, int(task_id), item_key=str(pid), status="cancelled",
                outcome="cancelled", reason="cancelled before start",
                finished=True, event_type="item_cancelled",
                event_message=f"paper {pid}: cancelled", event_level="warn")
        except Exception:
            pass


def _record_convert_failure(task_id: int, pid: int, detail: str,
                            status_code: int) -> None:
    res_entry = {"paper_id": pid, "status": "error", "detail": detail,
                 "http_status": status_code}

    def _mut(state, _pid=pid, _res=res_entry):
        state.setdefault("results", []).append(_res)
        state.setdefault("items", {})[str(_pid)] = "error"
        state["current"] = None

    _task_update(task_id, _mut,
                 item_kwargs={"item_key": str(pid), "status": "failed",
                              "outcome": "error", "reason": detail,
                              "result": res_entry, "finished": True},
                 event_type="item_failed",
                 event_message=f"paper {pid}: error {detail}",
                 event_level="warn")


@v1_router.get("/batch-progress/{batch_id}")
def batch_progress(batch_id: int) -> dict:
    """Poll legacy batch progress (conversion/acquisition), synthesised from
    the persistent task row (works after a service restart)."""
    task = None
    try:
        task = tasks_service.resolve_task(db, int(batch_id))
    except Exception:
        task = None
    if task is not None:
        if task["task_type"] == "acquire":
            from .acquire import runner as _acquire_runner
            p = _acquire_runner.progress(batch_id, db=db)
            if p is not None:
                p["batch_id"] = batch_id
                return p
        if task["task_type"] == "cdp_batch":
            return _cdp_progress_payload(task, batch_id)
        p = _progress_payload_from_task(task)
        p["batch_id"] = batch_id
        return p
    row = db._conn.execute(
        "SELECT status, detail FROM jobs WHERE id=?",
        (batch_id,)).fetchone()
    if row and row["status"] == "done":
        return {"batch_id": batch_id, "state": "done", **_parse_progress(row["detail"])}
    raise HTTPException(404, f"batch {batch_id} not found")


def _parse_progress(detail: str) -> dict:
    import re as _re
    m = _re.search(r"total=(\d+) done=(\d+)", detail or "")
    return {"total": int(m.group(1)) if m else 0,
            "done": int(m.group(2)) if m else 0}


@v1_router.post("/convert/{paper_id:int}")
def convert_to_md(paper_id: int) -> dict:
    return _convert_single_inline(paper_id)


def _convert_single_inline(paper_id: int) -> dict:
    """Synchronous single-paper conversion recorded as a one-item task."""
    _paper_or_404(paper_id)
    manager = _task_manager()
    st = _make_convert_state([paper_id])
    task, reused = tasks_service.create_task(
        db, task_type="convert_md", params={"paper_ids": [paper_id]},
        items=[{"item_key": str(paper_id), "paper_id": paper_id,
                "item_type": "paper"}],
        created_by="api")
    task_id = int(task["id"])
    if reused:
        if task["status"] in ("succeeded", "partial") and \
                (task.get("result") or {}).get("results"):
            return (task["result"]["results"][0])
    started = tasks_service.start_task(db, task_id, manager.boot_id)
    if not started.get("started"):
        raise HTTPException(409, "task is already running or cancelled")

    def _checkpoint():
        c = manager.checkpoint(task_id)
        if c.get("stop"):
            raise _TaskStopped(c.get("reason") or "stop")

    def _mut_single(state, status):
        state["current"] = None
        state["state"] = "done"
        state.setdefault("items", {})[str(paper_id)] = status
        state["done"] = 1 if status != "error" else 0

    try:
        r = _invoke_convert_one(paper_id, _checkpoint)
        status = r.get("status", "done")
        _task_update(task_id, lambda state: _mut_single(state, status),
                     item_kwargs={"item_key": str(paper_id),
                                  "status": "succeeded", "outcome": status,
                                  "result": r, "finished": True},
                     event_type="item_succeeded",
                     event_message=f"paper {paper_id}: {status}")
        res = {"paper_id": paper_id, **r}
        fin = tasks_service.finish_task(
            db, task_id, "succeeded", result={"results": [res], **res},
            worker_id=manager.boot_id,
            sync_job_status="done", sync_job_detail=f"total=1 done=1")
        if fin.get("ok"):
            _task_finalize_manifest(task_id)
        return r
    except _TaskStopped as stop:
        if stop.reason in ("terminal", "lost", "missing"):
            raise HTTPException(409, "task was interrupted or cancelled")
        _task_update(task_id, lambda state: _mut_single(state, "cancelled"),
                     item_kwargs={"item_key": str(paper_id),
                                  "status": "cancelled",
                                  "outcome": "cancelled", "finished": True},
                     event_type="item_cancelled",
                     event_message=f"paper {paper_id}: cancelled",
                     event_level="warn")
        tasks_service.finish_task(
            db, task_id, "cancelled", result={"cancelled": True},
            worker_id=manager.boot_id, cancelled=True,
            sync_job_status="done", sync_job_detail="cancelled")
        raise HTTPException(409, "conversion cancelled")
    except HTTPException as e:
        detail = str(e.detail)[:150]
        _task_update(task_id, lambda state: _mut_single(state, "error"),
                     item_kwargs={"item_key": str(paper_id),
                                  "status": "failed", "outcome": "error",
                                  "reason": detail, "finished": True},
                     event_type="item_failed",
                     event_message=f"paper {paper_id}: error {detail}",
                     event_level="warn")
        tasks_service.finish_task(
            db, task_id, "failed", result={"error": detail},
            worker_id=manager.boot_id, error_code="CONVERT_FAILED",
            error_message=detail,
            sync_job_status={501: "not_configured", 422: "bad_source_pdf"}
            .get(e.status_code, "error"), sync_job_detail=detail)
        raise


def _convert_one(paper_id: int, *, checkpoint=None) -> dict:
    """MinerU PDF->MD conversion - full loop: submit, poll, download, EXTRACT,
    land {md} in data/mineru, update files table and FTS. The zip is an
    intermediate product - never indexed into the library.

    ``checkpoint`` (optional callable) is consulted on each MinerU poll; it
    may raise to abort on task cancellation / lost lease.
    """
    from . import managed_v2 as mv2
    from .connectors.mineru import MineruClient
    row = _paper_or_404(paper_id)
    if row["md_status"] == "available":
        return {"status": "already_available", "note": "markdown already indexed"}
    p, _f = _resolve_file(paper_id, "pdf")
    try:
        client = MineruClient(cfg.get("connectors.mineru.endpoint"),
                              cfg.resolve_data_path(cfg.get("connectors.mineru.token_file")))
        # zip lands in a scratch area (intermediate product, NOT the library)
        scratch = cfg.root / "data" / "mineru_zip"
        # the title lets a >200-page volume be narrowed to its own chapter
        zip_path = client.wait_and_download(p, scratch, title=row["title"],
                                            tick=checkpoint)
        landed = _land_mineru(zip_path, paper_id)
        job_id = db.create_job(
            "convert_md", paper_id, "done",
            f"zip={zip_path}; md={landed['md_path']}; images={landed['images']}")
        # phase-6: MD now exists -> re-classify kind with the strongest
        # evidence (PPT-style decks: no abstract/refs, slide-like structure)
        try:
            md_text = Path(landed["md_path"]).read_text(encoding="utf-8",
                                                        errors="replace")
            _classify_and_set(paper_id,
                              row["folder"].split("/")[-1][:120], md_text)
        except Exception:
            pass
        return {"status": "converted", "zip": str(zip_path), "job_id": job_id, **landed}
    except _TaskStopped:
        raise
    except Exception as e:
        from .connectors.base import NotConfigured, PdfIncomplete
        msg = str(e)
        # 501 = credentials missing, 422 = OUR input is unusable (truncated
        # pdf: re-download, do not retry the conversion), 502 = the service
        # failed on a usable input
        if isinstance(e, NotConfigured) or "not configured" in msg.lower():
            status = 501
        elif isinstance(e, PdfIncomplete):
            status = 422
        else:
            status = 502
        job_id = db.create_job(
            "convert_md", paper_id,
            {501: "not_configured", 422: "bad_source_pdf"}.get(status, "error"),
            msg)
        raise HTTPException(status, f"{msg} (job #{job_id})")


def _land_mineru(zip_path: Path, paper_id: int) -> dict:
    """Extract the MinerU zip and land artifacts through AssetStore (v2).

    New schema-v2 content uses content-addressed ``{asset_id}.md`` and
    ``{asset_id}_images/`` directories; old databases keep the phase-8
    title-named mirror path through managed_v2 for backwards compatibility.
    """
    from . import managed_v2 as mv2
    import tempfile, zipfile
    with tempfile.TemporaryDirectory() as td:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(td)
        tdp = Path(td)
        md_files = sorted(tdp.rglob("full.md")) or sorted(tdp.rglob("*.md"))
        if not md_files:
            raise FileNotFoundError(f"no markdown found inside {zip_path}")
        src_md = md_files[0]
        img_dir = src_md.parent / "images"
        images = sorted(img_dir.glob("*")) if img_dir.is_dir() else []
        if not db.is_v2:
            landed = mv2.land_mineru_artifacts(cfg, db, paper_id, src_md, images)
            # legacy path below indexed files rows separately
            from . import managed_v2 as _mv2
            def _lp(p: Path) -> Path:
                s = str(p)
                return Path(_mv2._to_long_path(s)) if len(s) > 250 else p
            ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
            md_path = _lp(Path(str(landed["md_path"])))
            db.upsert_file(paper_id, "md", md_path,
                           Path(landed["md_path"]).name,
                           imp.sha256_of(md_path), md_path.stat().st_size, ts)
            if landed["image_dir"]:
                for img in sorted(Path(str(landed["image_dir"])).glob("*")):
                    lp = _lp(img)
                    db.upsert_file(paper_id, "image", lp, f"images/{img.name}",
                                   imp.sha256_of(lp), lp.stat().st_size, ts)
            db.set_status(paper_id, md_status="available")
            md_text = md_path.read_text(encoding="utf-8", errors="replace")
            db.reindex_fts(paper_id, md_body=md_text[:imp.FTS_MD_LIMIT])
            return landed
        # v2: AssetStore md_reconvert writes immutable asset files + components
        from .asset_store import AssetStore, state_aware_call
        md_text = src_md.read_text(encoding="utf-8", errors="replace")
        img_map = {f"images/{p.name}": p for p in images if p.is_file()}
        zip_sha = imp.sha256_of(zip_path)
        store = AssetStore(cfg, db)
        res = state_aware_call(
            db, paper_id, "md", f"convert:{paper_id}:{zip_sha}",
            lambda ik: store.md_reconvert(
                paper_id=paper_id, md_text=md_text, images=img_map,
                source="mineru", idempotency_key=ik,
                caller_id="convert-api"))
        md_path = Path(str(res.get("origin_path") or res["path"]))
        image_dir = None
        if res.get("images"):
            image_dir = cfg.root / "data" / "mineru" / f"{res['md_asset_id']}_images"
        return {"md_path": md_path, "image_dir": image_dir,
                "images": int(res.get("images") or 0),
                "asset_id": res.get("md_asset_id"),
                "link_id": res.get("link_id"),
                "components": res.get("components") or []}


@v1_router.get("/jobs")
def jobs(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return db.list_jobs(limit)


@v1_router.get("/usage")
def api_usage() -> dict:
    """Real API call counters (api_usage table) + quota reminders."""
    usage = db.api_usage_stats()
    return {
        "usage": usage,
        "elsevier": {"weekly_quota": 2000, "policy": "仅人工触发搜索,不用于批量补全"},
        "note": "Crossref/OpenAlex 按需逐篇补全;每次调用均记入 api_usage 表",
    }


# ---------------- phase-6: classify + smart title + closed loop ----------

from . import classify as clf  # noqa: E402


def _classify_and_set(paper_id: int, filename_stem: str,
                      md_text: str | None) -> None:
    importing_service.classify_and_set(db, paper_id, filename_stem, md_text)


def _smart_title_fixup(paper_id: int, stem: str) -> None:
    importing_service.smart_title_fixup(db, paper_id, stem)


def _NS(cr, oa):
    return importing_service._NS(cr, oa)


# ------------------------- review / confirm flow ----------------------------

_REVIEW_FIELDS = ("title", "authors", "year", "journal", "volume", "issue",
                  "pages", "doi", "abstract", "keywords", "kind")


class ReviewDecision(BaseModel):
    field: str
    action: str = Field(pattern="^(confirm|edit|reject)$")
    value: str | None = None


def _current_value(paper: dict, field: str):
    if field == "authors":
        return paper.get("authors") or []
    if field == "keywords":
        v = paper.get("keywords")
        return v if isinstance(v, list) else []
    return paper.get(field)


@v1_router.get("/review/queue")
def review_queue(max_conf: float = Query(0.75, ge=0.0, le=1.0),
                 limit: int = Query(100, ge=1, le=1000)) -> dict:
    """Papers whose metadata still needs human confirmation.

    An item enters the queue when any provenance-managed field is below
    `max_conf` confidence or missing entirely.
    """
    items = []
    for r in db.list_papers(sort="updated_desc"):
        prov = {p["field"]: p for p in db.provenance(r["id"])}
        weak, missing = [], []
        for f in _REVIEW_FIELDS:
            v = _current_value(r, f)
            if v in (None, "", []):
                if f in ("title", "year", "doi", "journal", "authors", "abstract"):
                    missing.append(f)
            elif prov.get(f) and prov[f]["confidence"] < max_conf:
                weak.append({"field": f, "value": v if not isinstance(v, list) else v,
                             "source": prov[f]["source"],
                             "confidence": prov[f]["confidence"]})
        if weak or missing:
            items.append({
                "paper_id": r["id"], "folder": r["folder"],
                "title": r["title"] or r["folder"].split("/")[-1],
                "weak_fields": weak, "missing_fields": missing,
                "pdf_status": r["pdf_status"], "md_status": r["md_status"],
            })
            if len(items) >= limit:
                break
    return {"count": len(items), "max_conf": max_conf, "items": items}


@v1_router.post("/review/{paper_id:int}")
def review_decide(paper_id: int, decisions: list[ReviewDecision]) -> dict:
    """Apply human decisions; every write lands as source='manual' (1.0) and
    can never be overwritten by automatic sources again.

    confirm -> keep the current value, mark it manual
    edit    -> replace with body value (required)
    reject  -> clear the field (explicit manual clear)
    """
    paper = _paper_detail(paper_id)  # full row incl. joined authors list
    applied = []
    for d in decisions:
        if d.field not in _REVIEW_FIELDS:
            continue
        if d.action == "confirm":
            value = _current_value(paper, d.field)
            if value in (None, "", []):
                applied.append({"field": d.field, "action": "noop-empty"})
                continue
            db.set_field(paper_id, d.field, value, "manual", 1.0)
            applied.append({"field": d.field, "action": "confirmed"})
        elif d.action == "edit":
            if d.value is None:
                raise HTTPException(422, f"edit requires a value for {d.field}")
            value: object = d.value
            if d.field == "year" and str(d.value).strip().isdigit():
                value = int(d.value)
            if d.field in ("authors", "keywords"):
                sep = ";" if d.field == "authors" else ","
                value = [s.strip() for s in d.value.split(sep) if s.strip()]
            db.set_field(paper_id, d.field, value, "manual", 1.0)
            applied.append({"field": d.field, "action": "edited"})
        else:  # reject
            db.set_field(paper_id, d.field, "", "manual", 1.0)
            applied.append({"field": d.field, "action": "rejected"})
    db.reindex_fts(paper_id)
    db.create_job("review", paper_id, "done",
                  "; ".join(f"{a['field']}:{a['action']}" for a in applied)[:500]
                  or "no decisions")
    return {"paper_id": paper_id, "applied": applied}


@v1_router.get("/duplicates")
def duplicates() -> dict:
    return merge_service.duplicate_report(db)


# ----------------------- phase-2: duplicate handling ------------------------

@v1_router.get("/duplicates/papers")
def duplicates_papers(min_score: float = Query(0.65, ge=0.0, le=1.0),
                      limit: int = Query(200, ge=1, le=2000)) -> dict:
    """Suspected same-work paper pairs (title similarity) for human merge."""
    return merge_service.suspected_pairs(db, min_score, limit)


@v1_router.post("/duplicates/auto-merge")
def duplicates_auto_merge() -> dict:
    """One click: merge every same_doi suspected pair following the keep-suggestion."""
    return merge_service.auto_merge_same_doi(db)


@v1_router.post("/duplicates/files/auto-mark")
def duplicates_files_auto_mark() -> dict:
    """Same-sha groups: keep one canonical file indexed, mark the rest
    'duplicate' (pure bookkeeping; nothing on disk changes)."""
    return merge_service.mark_duplicate_files(db)


@v1_router.post("/duplicates/files/rollback")
def duplicates_files_rollback() -> dict:
    """Restore ALL 'duplicate' file marks to 'indexed' (undo auto-mark)."""
    return merge_service.rollback_duplicate_marks(db)


@v1_router.get("/duplicates/versions")
def duplicates_versions() -> dict:
    """Papers holding multiple DIFFERENT pdf versions + primary suggestion."""
    return merge_service.version_conflicts(db)


@v1_router.get("/merges")
def merges(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return merge_service.list_merges(db, limit)


@v1_router.post("/merge/undo/{merge_log_id}")
def merge_undo(merge_log_id: int) -> dict:
    try:
        _task, result = operations_service.run_undo_merge(
            cfg, db, _task_manager(), merge_log_id, created_by="api")
        return result
    except KeyError:
        raise HTTPException(404, f"merge_log {merge_log_id} not found")
    except ValueError as e:
        raise HTTPException(409, str(e))


class BatchReviewBody(BaseModel):
    mode: str = Field(pattern="^(papers|source)$")
    paper_ids: list[int] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    max_conf: float = Field(0.75, ge=0.0, le=1.0)


@v1_router.post("/review/batch")
def review_batch(body: BatchReviewBody) -> dict:
    """Batch confirmation (phase-4): whole-paper mode confirms every
    below-threshold field of the given papers as manual; source mode
    confirms every field whose provenance source is in `sources`.
    Existing manual rules are unchanged (confirm keeps current values)."""
    targets = []
    if body.mode == "papers":
        ids = body.paper_ids
        if not ids:
            raise HTTPException(422, "paper_ids required in papers mode")
        targets = [int(i) for i in ids[:500]]
    else:
        if not body.sources:
            raise HTTPException(422, "sources required in source mode")

    confirmed, papers_touched = 0, set()
    for r in db.list_papers(sort="updated_desc"):
        pid = r["id"]
        if body.mode == "papers" and pid not in targets:
            continue
        prov = {p["field"]: p for p in db.provenance(pid)}
        detail = db._paper_detail(pid)
        for f in _REVIEW_FIELDS:
            pv = prov.get(f)
            if not pv:
                continue
            if body.mode == "papers":
                if pv["confidence"] >= body.max_conf:
                    continue
            else:  # source mode
                if pv["source"] not in body.sources:
                    continue
            value = _current_value(detail, f)
            if value in (None, "", []):
                continue
            db.set_field(pid, f, value, "manual", 1.0)
            confirmed += 1
            papers_touched.add(pid)
        db.reindex_fts(pid)
    db.create_job("review_batch", None, "done",
                  f"mode={body.mode} confirmed={confirmed} "
                  f"papers={len(papers_touched)}")
    return {"mode": body.mode, "fields_confirmed": confirmed,
            "papers_touched": sorted(papers_touched)}


# ----------------- phase-6 rework: existing-library re-identify ----------------

@v1_router.post("/reclassify")
def reclassify_library() -> dict:
    """Batch re-run classify + bibtex/truncation/fuzzy title on ALL papers.
    Provenance rules unchanged: manual fields are never touched; results
    tagged source=reclassify (kind) / reparse (title)."""
    from .connectors import crossref as cr, openalex as oa
    stats = {"papers": 0, "kind_changed": 0, "title_fixed_bibtex": 0,
             "title_fixed_truncated": 0, "title_fuzzy_completed": 0,
             "low_confidence_remaining": 0, "errors": []}
    for r in db.list_papers(sort="title_asc"):
        pid = r["id"]
        stats["papers"] += 1
        try:
            # read md if available
            md_text = None
            try:
                fp, _ = _resolve_file(pid, "md")
                md_text = fp.read_text(encoding="utf-8", errors="replace")
            except HTTPException:
                pass
            stem = r["folder"].split("/")[-1]
            stem_display = stem.replace("_", " ")  # bibtex expects spaces

            # 1. classify kind (reclassify provenance, 0.55-0.7)
            kind, conf, ev = clf.classify_paper(
                stem, md_text, r.get("journal"),
                has_title=bool(r.get("title")), has_doi=bool(r.get("doi")))
            old_kind = r.get("kind") or "article"
            if kind != old_kind:
                db.set_field(pid, "kind", kind, "reclassify", conf)
                stats["kind_changed"] += 1

            # 2. bibtex filename reparse
            bib = clf.parse_bibtex_filename(stem_display)
            if bib:
                db.set_field(pid, "year", bib["year"], "reparse", 0.6)
                db.set_field(pid, "journal", bib["journal"], "reparse", 0.6)
                db.set_field(pid, "volume", bib["volume"], "reparse", 0.6)
                db.set_field(pid, "authors", [bib["author"]], "reparse", 0.6)
                # clear title only if it looks like the author name
                _tl = (r.get("title") or "").lower()
                _al = bib["author"].lower()
                if _tl and (_tl == _al or _tl.startswith(_al) or
                            (_al in _tl and str(bib["year"]) in _tl)):
                    with db.tx() as c:
                        c.execute("UPDATE papers SET title=NULL WHERE id=?",
                                  (pid,))
                        c.execute("DELETE FROM metadata_provenance WHERE "
                                  "paper_id=? AND field='title'", (pid,))
                    stats["title_fixed_bibtex"] += 1
                # fuzzy complete
                title, meta = clf.fuzzy_complete_title(
                    db, _NS(cr, oa), "",
                    {"author": bib["author"], "year": bib["year"],
                     "journal": bib["journal"]})
                if title:
                    db.set_field(pid, "title", title, meta["source"],
                                 meta["confidence"])
                    stats["title_fuzzy_completed"] += 1

            # 3. truncation re-detect
            elif clf.detect_truncation(stem) or \
                    clf.detect_truncation(stem_display):
                db.set_field(pid, "title", stem_display, "reparse", 0.25)
                title, meta = clf.fuzzy_complete_title(
                    db, _NS(cr, oa), stem_display[:80], {})
                if title:
                    db.set_field(pid, "title", title, meta["source"],
                                 meta["confidence"])
                    stats["title_fixed_truncated"] += 1

            # 4. count remaining low-confidence
            prov = {p["field"]: p for p in db.provenance(pid)}
            tp = prov.get("title")
            if tp and tp["confidence"] < 0.5:
                stats["low_confidence_remaining"] += 1

            db.reindex_fts(pid)
        except Exception as e:
            stats["errors"].append({"paper_id": pid,
                                    "detail": str(e)[:150]})
    # summary kind distribution
    kind_dist = {}
    for r in db.list_papers(sort="title_asc"):
        k = r.get("kind") or "article"
        kind_dist[k] = kind_dist.get(k, 0) + 1
    db.create_job("reclassify", None, "done",
                  f"papers={stats['papers']} kind_changed={stats['kind_changed']} "
                  f"bibtex={stats['title_fixed_bibtex']} "
                  f"truncated={stats['title_fixed_truncated']} "
                  f"fuzzy={stats['title_fuzzy_completed']} "
                  f"low_conf={stats['low_confidence_remaining']}")
    return {**stats, "kind_distribution": kind_dist}


# ------------- phase-6: metadata-driven acquisition closed loop ------------

class AcquireBatchBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    convert: bool = False   # MinerU conversion per success is opt-in in batch
    #: which acquisition chain to run (GET /api/acquire/chains). Absent = the
    #: legacy OA-then-CDP loop below, unchanged.
    chain: str | None = None
    chains: list[str] | None = Field(None, min_length=1, max_length=32)
    idempotency_key: str | None = None


# ------------- 设置:项目里全部开关,由用户在界面上决定 -------------
# 纪律(用户 2026-12-07):启用 / 禁用不替用户决定。每个开关在 lithub/settings.py
# (或链路的 SWITCHES)里登记一次,app 窗口的「设置」自动生成控件。

class SettingsBody(BaseModel):
    #: {配置键: 新值}。只接受登记过的开关;没登记的键如实拒绝,不悄悄写进配置
    values: dict[str, Any] = Field(default_factory=dict)


class SettingsResetBody(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=200)


def _settings_note(action: str, keys: list[str], values: dict | None = None) -> None:
    """在任务列表里留一行:改了哪些开关(密钥只记「已更新」,不记内容)。"""
    from . import settings as settings_mod
    parts = []
    for key in keys:
        sw = settings_mod.find(key, cfg)
        if sw is None:
            parts.append(key)
        elif sw.kind == settings_mod.SECRET:
            parts.append(f"{sw.label}:已更新")
        else:
            val = (values or {}).get(key, settings_mod.value(cfg, sw))
            parts.append(f"{sw.label} = {json.dumps(val, ensure_ascii=False, default=str)[:80]}")
    try:
        db.create_job("settings", None, "done",
                      f"{action}: " + ";".join(parts)[:300])
    except Exception:
        pass


@v1_router.get("/settings")
def settings_get() -> dict:
    """「设置」窗口的内容:全部开关(按分组),各带当前值、默认值与默认值的来历。"""
    return settings_service.snapshot(cfg)


@v1_router.post("/settings")
def settings_apply(body: SettingsBody) -> dict:
    """「应用 / 保存」:把改动写进 config/config.local.json(先留一份备份)并立即生效,
    不用重启服务。先整体校验——有一项不合法就一项都不写,原因在 rejected 里逐项给出
    {键: 原因}(所以校验失败也回 200:这不是传输错误,窗口要把原因标在对应控件旁边)。
    响应的其余部分与 GET 相同;其中的 errors 始终只是「开关没加载出来」的列表。"""
    try:
        r = settings_service.apply(cfg, body.values)
    except ValueError as e:              # 配置文件本身不是合法 JSON 等
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"写入配置失败:{type(e).__name__}: {e}")
    if r["ok"]:
        _settings_note("已应用", r["ok"], body.values)
    return {**settings_service.snapshot(cfg), "applied": r["ok"], "rejected": r["errors"]}


@v1_router.post("/settings/reset")
def settings_reset(body: SettingsResetBody) -> dict:
    """「恢复默认」:把这些键从本地配置里删掉,回到登记时声明的默认行为。"""
    try:
        r = settings_service.reset(cfg, body.keys)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"写入配置失败:{type(e).__name__}: {e}")
    if r["ok"]:
        _settings_note("已恢复默认", r["ok"], {})
    return {**settings_service.snapshot(cfg), "applied": r["ok"], "rejected": r["errors"]}


@v1_router.get("/acquire/chains")   # static path BEFORE /api/acquire/{paper_id}
def acquire_chains() -> dict:
    """The registered acquisition chains for the page's chain selector.

    Rescans the hot-plug directory on every call, so a chain file dropped
    there shows up without a restart. A chain that failed to load is listed
    under `errors` with the reason - never silently missing."""
    from . import acquire
    try:
        chains, errors = acquire.collect(cfg)
    except Exception as e:          # the selector must not take the page down
        chains = []
        errors = [{"file": "lithub/acquire",
                   "error": f"{type(e).__name__}: {e}"}]
    return {"chains": [dict(acquire.describe(c, cfg), server_plan=True) for c in chains],
            "default_chain": cfg.get("acquire.default_chain") or "multisource",
            "fallback": bool(cfg.get("acquire.fallback", True)),
            "extensions_dir": str(acquire.registry.extensions_dir(cfg)),
            "errors": errors}


@v1_router.post("/acquire/batch")   # static path BEFORE /api/acquire/{paper_id}
def acquire_batch(body: AcquireBatchBody) -> dict:
    """Batch acquisition in a background thread. Progress: GET
    /api/batch-progress/{batch_id} (same poll endpoint as batch MD
    conversion).

    With `chain` (the page's chain selector): run that one chain through the
    acquire framework (lithub/acquire) - every file passes the same
    completeness / is-this-the-paper gate before it is landed. Without it:
    the legacy OA-then-CDP loop, unchanged."""
    if body.chain or body.chains:
        return _start_chain_batch(body)
    if len(body.paper_ids) > 50:
        raise HTTPException(422, "旧版批量获取一次最多接受 50 篇")
    return _start_legacy_acquire_batch(
        body.paper_ids, bool(body.convert),
        idempotency_key=body.idempotency_key, created_by="api")


def _start_legacy_acquire_batch(paper_ids: list[int], convert: bool, *,
                                idempotency_key: str | None = None,
                                created_by: str = "api") -> dict:
    pids = list(dict.fromkeys(int(p) for p in paper_ids))
    st = {"total": len(pids), "done": 0, "current": None,
          "items": {str(pid): "queued" for pid in pids},
          "state": "running", "cancelled": False}
    task, reused = tasks_service.create_task(
        db, task_type="acquire_legacy",
        params={"paper_ids": pids, "convert": bool(convert)},
        items=[{"item_key": str(pid), "paper_id": pid, "item_type": "paper"}
               for pid in pids],
        idempotency_key=idempotency_key, created_by=created_by,
        legacy_job={"kind": "batch_acquire", "status": "running",
                    "detail": f"total={len(pids)} done=0", "state": st})
    task_id = int(task["id"])
    batch_id = task.get("legacy_job_id") or task_id
    if reused:
        return {"batch_id": batch_id, "total": len(pids),
                "progress": f"/api/batch-progress/{batch_id}",
                "task_id": task_id, "reused": True, "state": task["status"]}
    manager = _task_manager()
    manager.spawn(task_id, _acquire_batch_run,
                  args=(task_id, batch_id, pids, bool(convert), manager),
                  name=f"acquire-legacy-{batch_id}")
    return {"batch_id": batch_id, "total": len(pids),
            "progress": f"/api/batch-progress/{batch_id}", "task_id": task_id}


@v1_router.post("/acquire/batch/{batch_id}/cancel")
def acquire_batch_cancel(batch_id: int) -> dict:
    """Stop an acquisition batch: the paper being fetched is finished, the
    rest are marked `cancelled`. (CDP batches have their own 「结束整批」
    button in the task panel and are not stopped here.)"""
    task = tasks_service.resolve_task(db, int(batch_id))
    if not task or task["task_type"] not in ("acquire", "acquire_legacy") \
            or task["status"] not in tasks_service.ACTIVE_STATUSES:
        raise HTTPException(404, f"batch {batch_id} is not running")
    res = _task_manager().request_cancel(int(task["id"]))
    if not res.get("ok"):
        raise HTTPException(404, f"batch {batch_id} is not running")
    return {"batch_id": batch_id,
            "state": "cancelled" if res.get("immediate") else "cancelling"}


def _acquire_batch_run(task_id: int, batch_id: int, paper_ids: list[int],
                       convert: bool, manager) -> None:
    started = tasks_service.start_task(db, int(task_id), manager.boot_id)
    if not started.get("started"):
        return
    done = 0
    aborted = False
    cancelled = False

    def _set(pid: int, display: str, item_status: str, *, outcome: str,
             reason: str = "", current: Any = _UNSET, inc_done: bool = False):
        nonlocal done
        if inc_done:
            done += 1

        def mut(state, _pid=str(pid), _display=display, _current=current):
            state["items"][_pid] = _display
            if _current is not _UNSET:
                state["current"] = _current
            state["done"] = done
            if _display == "cancelled":
                state["cancelled"] = True

        upd: dict[str, Any] = {"item_key": str(pid), "status": item_status,
                               "outcome": outcome, "finished": True}
        if reason:
            upd["reason"] = reason
        _task_update(task_id, mut, item_kwargs=upd,
                     event_type=("item_succeeded" if item_status == "succeeded"
                                 else "item_failed" if item_status == "failed"
                                 else "item_cancelled"),
                     event_message=f"paper {pid}: {display}",
                     event_level="info" if item_status == "succeeded" else "warn")

    try:
        for idx, pid in enumerate(paper_ids):
            cp = manager.checkpoint(int(task_id))
            if cp.get("stop"):
                if cp.get("reason") in ("terminal", "lost", "missing"):
                    aborted = True
                    return
                cancelled = True
                for rest in paper_ids[idx:]:
                    _set(rest, "cancelled", "cancelled", outcome="cancelled",
                         reason="cancelled before start", current=None)
                break
            _set(pid, "acquiring", "running", outcome="acquiring",
                 current=pid)
            try:
                row = db.paper_row(pid)
                if not row:
                    st = "not_found"
                elif (blocked := _keep_existing_pdf(row)):
                    _guard_unchecked(blocked)
                    st = "already_available"
                elif not row.get("doi"):
                    st = "no_doi"
                else:
                    r = _try_acquire(pid, row["doi"], row)
                    st = r.get("status", "error")
                    if st == "downloaded" and convert and \
                            db.paper_row(pid)["md_status"] != "available":
                        def _cp():
                            c = manager.checkpoint(int(task_id))
                            if c.get("stop"):
                                raise _TaskStopped(c.get("reason") or "stop")
                        try:
                            _invoke_convert_one(pid, _cp)
                        except _TaskStopped as stop:
                            if stop.reason in ("terminal", "lost", "missing"):
                                aborted = True
                                return
                            cancelled = True
                            _set(pid, "cancelled", "cancelled",
                                 outcome="cancelled", reason="cancelled by user",
                                 current=None)
                            for rest in paper_ids[idx + 1:]:
                                _set(rest, "cancelled", "cancelled",
                                     outcome="cancelled",
                                     reason="cancelled before start", current=None)
                            break
                        except HTTPException:
                            pass
                cp = manager.checkpoint(int(task_id))
                if cp.get("stop") and cp.get("reason") in (
                        "terminal", "lost", "missing"):
                    aborted = True
                    return
                inc = st not in ("error", "not_found", "no_doi")
                item_ok = st in ("downloaded", "already_available")
                _set(pid, st, "succeeded" if item_ok else "failed",
                     outcome=st, current=None, inc_done=inc)
            except HTTPException as e:
                st = f"error: {str(e.detail)[:80]}"
                _set(pid, st, "failed", outcome="error", reason=st,
                     current=None, inc_done=True)
            except Exception as e:
                st = f"error: {str(e)[:80]}"
                _set(pid, st, "failed", outcome="error", reason=st,
                     current=None, inc_done=True)
            try:
                with db.tx() as c:
                    if task_has_legacy_job(task_id):
                        c.execute("UPDATE jobs SET detail=? WHERE id=?",
                                  (f"total={len(paper_ids)} done={done}",
                                   batch_id))
            except Exception:
                pass
    finally:
        if aborted:
            return
        task_now = tasks_service.get_task(db, int(task_id))
        if task_now["status"] in tasks_service.TERMINAL_STATUSES:
            return
        state_now = dict(task_now.get("state") or {})
        state_now["current"] = None
        state_now["state"] = "done"
        cancelled = cancelled or bool(task_now.get("cancel_requested"))
        try:
            tasks_service.update_state(db, int(task_id), state_now, merge=False)
        except Exception:
            pass
        items = tasks_service.list_items(db, int(task_id))
        final_status = ("cancelled" if cancelled
                        else tasks_service.derive_terminal_status(items))
        result = {"total": len(paper_ids), "done": done,
                  "cancelled": cancelled,
                  "items": dict(state_now.get("items") or {})}
        fin = tasks_service.finish_task(
            db, int(task_id), final_status, result=result,
            worker_id=manager.boot_id, cancelled=cancelled,
            sync_job_status="done",
            sync_job_detail=f"total={len(paper_ids)} done={done}")
        if fin.get("ok"):
            _task_finalize_manifest(task_id)


def task_has_legacy_job(task_id: int) -> bool:
    row = db._conn.execute("SELECT legacy_job_id FROM tasks WHERE id=?",
                           (int(task_id),)).fetchone()
    return bool(row and row["legacy_job_id"] is not None)


def _acquisition_plan(names, ids, convert, key, created_by, retry_of=None):
    from . import acquire
    from .services.acquisition import start_plan
    if (not isinstance(names, list) or len(names) > 32 or not names or
            any(not isinstance(n, str) or not n or acquire.get(n, cfg) is None for n in names)):
        raise tasks_service.TaskInvalid("获取链路列表为空或含有未注册的链路")

    def launch(name, group, child_key):
        return _start_chain_batch(AcquireBatchBody(
            paper_ids=group, chain=name, convert=convert,
            idempotency_key=child_key), created_by=created_by)
    from . import settings
    window = settings.value(cfg, settings.find("acquire.fallback_window", cfg))
    return start_plan(db, _task_manager(), names, ids, launch, created_by=created_by,
                      fallback_window=window,
                      key=key, convert=convert, retry_of=retry_of)


def _start_chain_batch(body: AcquireBatchBody, *,
                       created_by: str = "api") -> dict:
    """POST /api/acquire/batch with a `chain`: run ONE named acquisition
    chain (lithub/acquire). The page sequences chains itself and calls this
    once per chain with the papers still missing a pdf."""
    import inspect
    from . import acquire
    from .connectors.base import NotConfigured
    if body.chains:
        if body.chain:
            raise HTTPException(422, "chain 和 chains 只能选一项")
        return _acquisition_plan(body.chains, body.paper_ids, body.convert,
                                 body.idempotency_key, created_by)
    if len(body.paper_ids) > 50:
        return _acquisition_plan([body.chain], body.paper_ids, body.convert,
                                 body.idempotency_key, created_by)
    chain = acquire.get(body.chain, cfg)
    if chain is None:
        raise HTTPException(404, (
            f"没有名为 '{body.chain}' 的获取链路;"
            "GET /api/acquire/chains 列出全部已注册的链路"))
    try:
        if chain.EXECUTION == acquire.CHAIN:
            # Pass only the kwargs the chain's run_batch accepts so older
            # hot-plug chains keep working; cdp's run_batch accepts both.
            params = inspect.signature(chain.run_batch).parameters
            accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD
                             for p in params.values())
            kwargs: dict[str, Any] = {}
            if body.idempotency_key is not None and (
                    accepts_kw or "idempotency_key" in params):
                kwargs["idempotency_key"] = body.idempotency_key
            if created_by != "api" and (
                    accepts_kw or "created_by" in params):
                kwargs["created_by"] = created_by
            return chain.run_batch(body.paper_ids, **kwargs)
        return acquire.runner.start(
            chain, body.paper_ids, cfg=cfg, db=db, skip_group=SKIP_GROUP,
            convert_hook=_convert_one if body.convert else None,
            log=lambda text: _append_batch_log(cfg, text),
            idempotency_key=body.idempotency_key, created_by=created_by)
    except NotConfigured as e:
        job_id = db.create_job("batch_acquire", None, "not_configured",
                               f"chain={chain.NAME}: {e}"[:300])
        raise HTTPException(501, f"{e} (job #{job_id})")


@v1_router.post("/acquire/{paper_id}")
def acquire_fulltext(paper_id: int,
                     convert: bool = Query(True)) -> dict:
    """DOI-driven acquisition: OA (Unpaywall) first, then the dedicated-CDP
    downloader; on success auto-trigger MinerU conversion and VERIFY the
    converted MD is the same work (title-words/DOI/author signals) before
    letting remote metadata overwrite local heuristics. manual never
    overwritten (existing provenance rules)."""
    row = _paper_or_404(paper_id)
    doi = row.get("doi")
    if not doi:
        raise HTTPException(400, "paper has no doi")
    if (blocked := _keep_existing_pdf(row)):
        _guard_unchecked(blocked)
        acquired = {"status": "already_available"}
    else:
        acquired = _try_acquire(paper_id, doi, row)
    result = {"acquire": acquired}
    if acquired.get("status") not in ("downloaded", "already_available"):
        db.create_job("acquire", paper_id, acquired.get("status", "error"),
                      json.dumps(acquired, ensure_ascii=False)[:300])
        return result
    # auto-convert
    if convert and db.paper_row(paper_id)["md_status"] != "available":
        try:
            conv = _convert_one(paper_id)
            result["convert"] = conv
        except HTTPException as e:
            result["convert"] = {"status": "error", "detail": str(e.detail)}
    # verify MD vs metadata
    verify = _verify_and_apply(paper_id)
    result["verify"] = verify
    db.create_job("acquire", paper_id, "done",
                  json.dumps({"acquire": acquired.get("status"),
                              "verify": verify.get("match")},
                             ensure_ascii=False)[:300])
    return result


def _download_pdf_verified(url: str, dest: Path) -> bool:
    """Download only when the response is actually a PDF (content-type or
    magic bytes). Landing pages are NOT saved as paper.pdf."""
    import requests
    with requests.get(url, stream=True, timeout=120,
                      headers={"User-Agent": "LiteratureHub/0.1"}) as r:
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        first = next(r.iter_content(8192), b"")
        if "pdf" not in ctype.lower() and not first.startswith(b"%PDF"):
            return False
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as f:
            f.write(first)
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
    return dest.is_file() and dest.stat().st_size > 1024


def _try_acquire(paper_id: int, doi: str, row: dict) -> dict:
    """OA first (Unpaywall when configured, OpenAlex pdf urls otherwise;
    content-verified), then dedicated-CDP. Phase-8: pdfs land title-named."""
    from . import managed_v2 as mv2
    oa = _try_open_access(doi)
    if oa.get("is_oa"):
        urls = oa.get("oa_urls") or ([oa["oa_url"]] if oa.get("oa_url") else [])
        tmp = cfg.root / "data" / "downloads" / row["folder"][:120] / "paper.pdf"

        def _register(dest: Path, **extra) -> dict:
            if db.is_v2:
                from .asset_store import AssetStore
                import uuid as _uuid
                rr = AssetStore(cfg, db).redownload(
                    paper_id=paper_id, source_path=dest,
                    source_ref=str(extra.get("url") or "acquire"),
                    idempotency_key=f"acquire:{paper_id}:{_uuid.uuid4().hex}",
                    caller_id="acquire-api")
                final = Path(str(rr.get("origin_path") or rr["path"]))
            else:
                final = mv2.land_pdf(cfg, db, paper_id, dest)   # -> {title}.pdf
                db.upsert_file(paper_id, "pdf", final, final.name,
                               imp.sha256_of(final), final.stat().st_size, "")
                db.set_status(paper_id, pdf_status="available")
            return {"status": "downloaded", "via": "open_access",
                    "pdf_path": str(final), **extra}

        for i, url in enumerate(urls):
            try:
                if _download_pdf_verified(url, tmp):
                    return _register(tmp, url=url, tried=i + 1, of=len(urls))
            except Exception as e:
                db.create_job("acquire", paper_id, "error",
                              f"oa download failed ({url[:80]}): {e}")
        # site adapter: OA DOIs on mdpi.com expose /pdf next to landing
        try:
            import requests
            landing = requests.get(
                f"https://doi.org/{doi}", timeout=30, allow_redirects=True,
                headers={"User-Agent": "LiteratureHub/0.1"}).url
            if "mdpi.com" in landing and not landing.endswith("/pdf"):
                pdf_guess = landing.rstrip("/") + "/pdf"
                if _download_pdf_verified(pdf_guess, tmp):
                    return _register(tmp, url=pdf_guess,
                                     tried=len(urls) + 1, of=len(urls) + 1,
                                     adapter="mdpi")
        except Exception as e:
            db.create_job("acquire", paper_id, "error",
                          f"mdpi adapter failed: {e}")
        db.create_job("acquire", paper_id, "error",
                      f"oa urls yielded no pdf ({len(urls)} tried)")
    # fall back to the existing /api/download logic (CDP, honest statuses)
    return download_pdf(paper_id)


def _verify_and_apply(paper_id: int) -> dict:
    """Verify converted MD is the same work; on yes let remote (elsevier/
    crossref/openalex) metadata win over filename heuristics via a fresh
    enrich; on no/uncertain flag for review, never overwrite."""
    row = db.paper_row(paper_id)
    md_text = None
    try:
        fp, _ = _resolve_file(paper_id, "md")
        md_text = fp.read_text(encoding="utf-8", errors="replace")
    except HTTPException:
        return {"match": "no_md", "detail": "无可校验的 Markdown"}
    first_author = (row.get("authors") or "")  # papers row: authors via join
    fa = None
    arow = db._conn.execute(
        "SELECT a.name FROM paper_authors pa JOIN authors a ON "
        "a.id=pa.author_id WHERE pa.paper_id=? ORDER BY pa.position LIMIT 1",
        (paper_id,)).fetchone()
    if arow:
        fa = arow["name"]
    verdict = clf.verify_md_matches(md_text, row.get("title"),
                                    row.get("doi_normalized"), fa)
    if verdict["match"] == "yes":
        out = imp.enrich_from_remotes(
            db, paper_id,
            crossref_mailto=cfg.get("connectors.crossref.mailto"),
            openalex_mailto=cfg.get("connectors.openalex.mailto"))
        verdict["enrich"] = {k: v.get("status") if isinstance(v, dict) else v
                             for k, v in out.items()}
        db.reindex_fts(paper_id)
    else:
        db.create_job("verify_mismatch", paper_id, verdict["match"],
                      json.dumps(verdict["signals"], ensure_ascii=False)[:300])
    return verdict


# ------------- phase-8 §4: CDP batch download with per-domain gates -------

class CdpBatchBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    idempotency_key: str | None = None


_CDP_KINDS = ("article", "conference", "thesis")
#: how long a new CDP batch waits for the previous one to wind down
_CDP_SINGLEFLIGHT_WAIT_S = 30.0


def _append_batch_log(cfg_obj, text: str) -> None:
    """Append-only error log next to the data dir: survives service restarts
    AND the per-paper jobs.detail overwrites. This is where download/land
    failures must end up so they can be diagnosed from the shared drive."""
    try:
        log = cfg_obj.root / "data" / "cdp_batch_errors.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            from .db import now
            f.write(f"\n[{now()}] {text}\n")
    except Exception:
        pass


def _write_unsupported_report(cfg_obj, batch_id: int, st: dict) -> None:
    """Append the batch's unsupported-publisher list to a markdown doc the
    user (and any AI session) can read later: which suppliers are missing,
    each with a doi + sample title, plus the integration dev-flow."""
    seen = st.get("unsupported_seen") or {}
    if not seen:
        return
    try:
        doc = cfg_obj.root / "data" / "unsupported_publishers.md"
        doc.parent.mkdir(parents=True, exist_ok=True)
        header_needed = not doc.exists()
        with open(doc, "a", encoding="utf-8") as f:
            if header_needed:
                f.write("# 未收录出版商清单（CDP 批量下载自动收集）\n\n"
                        "每个批次遇到的、`cdp_publishers/` 尚无策略文件的出版商"
                        "都会汇总在这里。开发流程：让 AI 解析该站文章页 HTML → "
                        "按模板新增 `lithub/connectors/cdp_publishers/<名称>.py`"
                        "（NAME/DOMAINS/run + 一个流程模板）→ `python -m pytest "
                        "tests` → 重启服务即自动生效。\n")
            from .db import now
            f.write(f"\n## 批次 #{batch_id}（{now()}，共 {len(seen)} 家）\n\n")
            for host, info in seen.items():
                f.write(f"- **{host}** — 示例文献: {info['title']} "
                        f"(paper #{info['paper_id']}, DOI: {info['doi']})\n")
    except Exception:
        pass


def _new_cdp_state(paper_ids: list[int]) -> dict:
    """Serializable CDP batch state (persisted in tasks.state_json['cdp'])."""
    return {
        "total": len(paper_ids), "done": 0, "current": None,
        "items": {int(pid): "queued" for pid in paper_ids},
        "confirmed_domains": set(), "pending_domain": None, "pending_key": None,
        "unsupported_seen": {}, "cancelled": False, "state": "running",
        "pending": None, "skipped_paper": None, "skipped": [], "results": [],
        "detail": "",
    }


def _cdp_state_from_json(raw: Any) -> dict:
    st = _new_cdp_state([])
    if not isinstance(raw, dict):
        return st
    st.update({k: v for k, v in raw.items() if k not in ("event", "panel_event")})
    items = raw.get("items") if isinstance(raw.get("items"), dict) else {}
    st["items"] = {}
    for k, v in items.items():
        try:
            st["items"][int(k)] = v
        except (TypeError, ValueError):
            st["items"][k] = v
    st["confirmed_domains"] = set(raw.get("confirmed_domains") or [])
    st["skipped"] = list(raw.get("skipped") or [])
    st["results"] = list(raw.get("results") or [])
    st["unsupported_seen"] = dict(raw.get("unsupported_seen") or {})
    st["pending"] = raw.get("pending") if isinstance(raw.get("pending"), dict) else None
    st.setdefault("detail", "")
    st["state"] = raw.get("state", "running")
    return st


def _cdp_state_to_json(st: dict) -> dict:
    out = dict(st)
    out["items"] = {str(k): v for k, v in (st.get("items") or {}).items()}
    out["confirmed_domains"] = sorted(str(x) for x in
                                      (st.get("confirmed_domains") or ()))
    out.pop("event", None)
    out.pop("panel_event", None)
    return out


def _cdp_task(ident: int) -> dict | None:
    """Resolve a CDP batch by its external ``batch_id`` (legacy_job_id)."""
    try:
        task = tasks_service.resolve_task(db, int(ident))
    except Exception:
        return None
    if task and task.get("task_type") == "cdp_batch":
        return task
    return None


def _cdp_task_by_id(task_id: int) -> dict | None:
    """Resolve a CDP task by internal ``tasks.id`` (workers/panel helpers).

    Internal helpers must never go through the public batch-id resolver:
    another task's legacy_job_id can equal this task's id.
    """
    try:
        task = tasks_service.get_task(db, int(task_id))
    except Exception:
        return None
    if task and task.get("task_type") == "cdp_batch":
        return task
    return None


def _cdp_load(task_or_ident) -> dict:
    task = task_or_ident if isinstance(task_or_ident, dict) else _cdp_task_by_id(int(task_or_ident))
    if not task:
        return _new_cdp_state([])
    return _cdp_state_from_json((task.get("state") or {}).get("cdp"))


def _cdp_item_status(value: Any, awaiting: bool = False) -> tuple[str, str, bool]:
    v = str(value if value is not None else "queued")
    base = v.split(":")[0]
    if base == "queued":
        return "queued", "", False
    if base == "downloaded":
        return "succeeded", "downloaded", True
    if base == "skipped_by_user":
        return "cancelled", "skipped_by_user", True
    if base == "cancelled":
        return "cancelled", "cancelled", True
    if base in ("human_verify", "Human_verify"):
        return ("awaiting_user" if awaiting else "running"), "human_verify", False
    if base in ("error", "worker_died") or v.startswith("error"):
        return "failed", v[:120], True
    if base == "interrupted":
        return "interrupted", "interrupted", True
    return "running", v[:120], False


def _cdp_sync_items(c, task_id: int, st: dict, *, awaiting: bool = False) -> None:
    ts = tasks_service.now_iso()
    rows = {str(r["item_key"]): dict(r) for r in c.execute(
        "SELECT * FROM task_items WHERE task_id=?", (int(task_id),))}
    for pid, disp in (st.get("items") or {}).items():
        row = rows.get(str(pid))
        if not row:
            continue
        status, outcome, finished = _cdp_item_status(disp, awaiting=awaiting)
        if row["status"] == status and row["outcome"] == outcome:
            continue
        if finished:
            c.execute(
                "UPDATE task_items SET status=?, outcome=?, "
                "finished_at=COALESCE(finished_at, ?), updated_at=? WHERE id=?",
                (status, outcome, ts, ts, int(row["id"])))
        else:
            c.execute(
                "UPDATE task_items SET status=?, outcome=?, updated_at=?, "
                "started_at=CASE WHEN ?='queued' THEN started_at ELSE COALESCE(started_at,?) END "
                "WHERE id=?", (status, outcome, ts, status, ts, int(row["id"])))


def _cdp_mutate(task_id: int, mutator, *, event_type: str | None = None,
                event_message: str = "", event_level: str = "info",
                event_data: Any = None, awaiting: bool | None = None) -> Any:
    """Atomically load/mutate/save tasks.state_json['cdp'] and sync items."""
    tid = int(task_id)

    def _wrap(state):
        raw = state.get("cdp") if isinstance(state.get("cdp"), dict) else {}
        st = _cdp_state_from_json(raw)
        out = mutator(st)
        state["cdp"] = _cdp_state_to_json(st)
        return out

    def _in_tx(c, row, state, res):
        cdp_raw = state.get("cdp") if isinstance(state.get("cdp"), dict) else {}
        st = _cdp_state_from_json(cdp_raw)
        is_await = bool(awaiting) if awaiting is not None else (
            row.get("status") == "awaiting_user")
        _cdp_sync_items(c, tid, st, awaiting=is_await)

    _, out = tasks_service.mutate_state(
        db, tid, _wrap, event_type=event_type, event_message=event_message,
        event_level=event_level, event_data=event_data, in_tx=_in_tx)
    return out


def _cdp_derive_status(items: list[dict]) -> str:
    """Terminal task status for a CDP batch (skipped-by-user is not a failure)."""
    if not items:
        return "succeeded"
    total = len(items)
    succ = sum(1 for i in items if i.get("status") == "succeeded")
    failed = sum(1 for i in items if i.get("status") == "failed")
    skipped = sum(1 for i in items
                  if i.get("status") == "cancelled"
                  and i.get("outcome") == "skipped_by_user")
    inter = sum(1 for i in items if i.get("status") == "interrupted")
    cancelled = sum(1 for i in items if i.get("status") == "cancelled"
                    and i.get("outcome") != "skipped_by_user")
    if succ == total:
        return "succeeded"
    if succ > 0:
        return "partial"
    if failed > 0:
        return "failed"
    if inter > 0:
        return "interrupted"
    if skipped > 0:
        return "partial"
    if cancelled == total:
        return "cancelled"
    return "failed"


def _cdp_get(task_id: int) -> dict:
    try:
        return _cdp_load(int(task_id))
    except Exception:
        return _new_cdp_state([])


def _cdp_set_awaiting(task_id: int, waiting: bool,
                      awaiting_until: str | None = None) -> None:
    tid = int(task_id)
    ts = tasks_service.now_iso()
    old = _cdp_task_by_id(tid)
    old_status = old["status"] if old else ""

    def _in_tx(c, row, state, res):
        if waiting:
            c.execute(
                "UPDATE tasks SET status='awaiting_user', "
                "awaiting_since=COALESCE(awaiting_since, ?), awaiting_until=?, "
                "updated_at=? WHERE id=? AND status IN "
                "('queued','running','awaiting_user')",
                (ts, awaiting_until, ts, tid))
        else:
            c.execute(
                "UPDATE tasks SET status='running', awaiting_since=NULL, "
                "awaiting_until=NULL, updated_at=? WHERE id=? AND "
                "status='awaiting_user'", (ts, tid))
        cdp_raw = state.get("cdp") if isinstance(state.get("cdp"), dict) else {}
        _cdp_sync_items(c, tid, _cdp_state_from_json(cdp_raw),
                        awaiting=bool(waiting))

    event_type = None
    event_message = ""
    if waiting and old_status != "awaiting_user":
        event_type = "awaiting_user"
        event_message = "cdp batch waiting for a human decision"
    elif not waiting and old_status == "awaiting_user":
        event_type = "awaiting_user_resolved"
        event_message = "human decision resolved"
    tasks_service.mutate_state(
        db, tid, lambda state: None, event_type=event_type,
        event_message=event_message,
        event_data={"awaiting_until": awaiting_until} if event_type else None,
        in_tx=_in_tx)


def _cdp_progress_payload(task: dict, batch_id: int | None = None) -> dict:
    st = _cdp_state_from_json((task.get("state") or {}).get("cdp") or {})
    active = task["status"] in tasks_service.ACTIVE_STATUSES
    if task["status"] == "interrupted" or task.get("inspection_required"):
        state = "interrupted"
    elif active:
        state = "running"
    elif st.get("state") == "error":
        state = "error"
    else:
        state = st.get("state") or "done"
        if state == "running":
            state = "done"
    pending = st.get("pending")
    pending_domain = st.get("pending_domain")
    bid = batch_id if batch_id is not None else (
        task.get("legacy_job_id") or task["id"])
    items_out = {str(k): v for k, v in (st.get("items") or {}).items()}
    detail = st.get("detail") or ""
    if state == "interrupted" and not detail:
        detail = ("任务中断(worker 失联/租约过期): 浏览器现场与 pending 状态已保留,"
                  "需要人工检查后显式重试;不会自动重跑")
    return {
        "batch_id": bid,
        "task_id": task["id"],
        "task_status": task["status"],
        "state": state,
        "total": int(st.get("total") or 0),
        "done": int(st.get("done") or 0),
        "current": st.get("current"),
        "items": items_out,
        "pending_domain": pending_domain,
        "pending": pending,
        "detail": detail,
        "skipped": list(st.get("skipped") or []),
        "unsupported_seen": dict(st.get("unsupported_seen") or {}),
        "action_required": ("decision" if pending
                            else "confirm-domain" if pending_domain else None),
        "cancelled": bool(st.get("cancelled") or task.get("cancel_requested")),
        "results": list(st.get("results") or [])[-20:],
        "interrupted": task["status"] == "interrupted",
        "inspection_required": bool(task.get("inspection_required")),
    }


def _cdp_finish(task_id: int, final_status: str, *, result: dict,
                error_code: str = "", error_message: str = "",
                inspection_required: bool | None = None,
                cancelled: bool = False, job_status: str = "done",
                job_detail: str = "", event_message: str = "",
                event_level: str = "info",
                worker_id: str | None = None) -> dict:
    manifest = tasks_service.write_manifest(
        db, int(task_id), cfg.root, status_override=final_status,
        extra={"result": result})
    fin = tasks_service.finish_task(
        db, int(task_id), final_status, result=result,
        worker_id=worker_id,
        error_code=error_code, error_message=error_message,
        inspection_required=inspection_required, cancelled=cancelled,
        event_message=event_message, event_level=event_level,
        sync_job_status=job_status, sync_job_detail=job_detail)
    if fin.get("ok") and manifest.get("ok"):
        try:
            tasks_service.add_artifact(
                db, int(task_id), kind="manifest", scope="manifest",
                label="manifest.json", path=manifest["path"],
                sha256=manifest["sha256"], size=manifest["size"])
        except Exception:
            pass
    return fin


def _start_cdp_batch(paper_ids: list[int], *, idempotency_key: str | None = None,
                     retry_of_task_id: int | None = None,
                     created_by: str = "api") -> dict:
    """Start ONE CDP batch: idempotency, eligibility, single-flight, persistent
    task + background worker.

    SINGLE-FLIGHT: two batches at once would spawn two Chrome instances on
    the SAME debug port; starting a new batch cancels any running one first
    and waits up to 30s for it to wind down."""
    import time as _t

    raw_ids = [int(p) for p in paper_ids]
    deduped = list(dict.fromkeys(raw_ids))
    params = {"paper_ids": deduped}
    if idempotency_key:
        existing = tasks_service.lookup_idempotent(
            db, task_type="cdp_batch", idempotency_key=idempotency_key,
            params=params)
        if existing is not None:
            prog = _cdp_progress_payload(existing)
            return {"batch_id": prog["batch_id"],
                    "eligible": [int(it["paper_id"]) for it in
                                 tasks_service.list_items(db, int(existing["id"]))
                                 if it.get("paper_id") is not None],
                    "rejected": [], "progress":
                    f"/api/cdp/batch/{prog['batch_id']}/progress",
                    "task_id": existing["id"], "reused": True,
                    "state": existing["status"]}

    # 没有一篇够格的请求不该惊动任何东西:不取消正在跑的批次、不建任务、更不拉起
    # Chrome。
    eligible, rejected = _cdp_eligible(raw_ids)
    if not eligible:
        return _cdp_nothing_to_do(rejected)

    manager = _task_manager()
    active = tasks_service.list_active_tasks(db, task_type="cdp_batch")
    for t in active:
        try:
            manager.request_cancel(int(t["id"]))
        except Exception:
            pass
    deadline = _t.time() + _CDP_SINGLEFLIGHT_WAIT_S
    while _t.time() < deadline:
        try:
            remaining = tasks_service.list_active_tasks(db, task_type="cdp_batch")
        except Exception:
            remaining = []
        if not remaining:
            break
        _t.sleep(0.05)
    else:
        raise HTTPException(
            409, "上一个 CDP 批次仍在收尾(下载中的文件不中断),请稍候几秒重试;"
                 "或点击右上角「关闭后台服务」后重新启动")

    # 等旧批次收尾的那几秒里它可能刚好落地了 PDF:开跑前再算一遍
    eligible, rejected = _cdp_eligible(raw_ids)
    if not eligible:
        return _cdp_nothing_to_do(rejected)

    state = _new_cdp_state(eligible)
    task, reused = tasks_service.create_task(
        db, task_type="cdp_batch", params=params,
        items=[{"item_key": str(pid), "paper_id": pid, "item_type": "paper",
                "max_attempts": _MAX_ATTEMPTS} for pid in eligible],
        idempotency_key=idempotency_key, created_by=created_by,
        requires_inspection=True, retry_of_task_id=retry_of_task_id,
        legacy_job={"kind": "batch_cdp", "status": "running",
                    "detail": f"total={len(eligible)} done=0",
                    "state": {"cdp": _cdp_state_to_json(state)}})
    task_id = int(task["id"])
    batch_id = task.get("legacy_job_id") or task_id
    if reused:
        prog = _cdp_progress_payload(task)
        return {"batch_id": prog["batch_id"],
                "eligible": [int(it["paper_id"]) for it in
                             tasks_service.list_items(db, task_id)
                             if it.get("paper_id") is not None],
                "rejected": [], "progress":
                f"/api/cdp/batch/{prog['batch_id']}/progress",
                "task_id": task_id, "reused": True, "state": task["status"]}
    manager.spawn(task_id, _cdp_batch_run,
                  args=(task_id, batch_id, eligible, manager),
                  name=f"cdp-{batch_id}")
    return {"batch_id": batch_id, "eligible": eligible, "rejected": rejected,
            "progress": f"/api/cdp/batch/{batch_id}/progress",
            "task_id": task_id}


def _cdp_nothing_to_do(rejected: list[dict]) -> dict:
    """Answer of a CDP batch request in which no paper is eligible: nothing was
    started, so there is no batch_id and no progress to poll."""
    return {"batch_id": None, "eligible": [], "rejected": rejected,
            "progress": None}


def _guard_unchecked(reason):
    from .services.acquisition import UNCHECKED
    if reason.startswith(UNCHECKED):
        raise HTTPException(409, reason)


def _keep_existing_pdf(row):
    from .services.acquisition import existing_pdf
    return existing_pdf(db, cfg, row)


def _cdp_eligible(paper_ids: list[int]) -> tuple[list[int], list[dict]]:
    """(eligible, rejected): which papers a CDP batch may try. Pure lookup - no
    side effects, which is why _start_cdp_batch can call it twice."""
    eligible, rejected = [], []
    marked = db.skipped_paper_ids()      # per-paper memory, never per publisher
    # The "不可获取-无权限/需付费" group IS the human's archive of papers that
    # cannot be fetched (every 跳过本篇 files the paper there; put there by
    # hand = same verdict). It used to be ignored here, so a batch re-tried
    # papers the user had already archived (2026-10-19, paper #271).
    skip_gid = db.group_id_by_name(SKIP_GROUP)
    archived = set(db.group_paper_ids(skip_gid)) if skip_gid else set()
    for pid in paper_ids:
        row = db.paper_row(pid)
        if not row:
            rejected.append({"paper_id": pid, "reason": "not_found"})
        elif row["kind"] not in _CDP_KINDS:
            rejected.append({"paper_id": pid, "reason":
                             f"kind={row['kind']} not in article|conference|thesis"})
        elif (existing := _keep_existing_pdf(row)):
            rejected.append({"paper_id": pid, "reason": existing})
        elif not (row.get("doi") or "").strip():
            rejected.append({"paper_id": pid, "reason": "no doi"})
        elif pid in marked:
            # "记住这篇文献": the human already judged THIS paper unobtainable
            # (needs_payment / needs_login / no_access). Skipped silently -
            # the panel showed the reason when it was ticked.
            rejected.append({"paper_id": pid, "reason":
                             "已记住:这篇文献需人工获取(在面板可撤销)"})
        elif pid in archived:
            rejected.append({"paper_id": pid, "reason":
                             f"已归档为「{SKIP_GROUP}」"
                             "(从该分组移除后可重试)"})
        else:
            eligible.append(pid)
    return eligible, rejected


@v1_router.post("/cdp/batch")
def cdp_batch(body: CdpBatchBody) -> dict:
    """Batch PDF download via visible CDP-controlled Chrome (the human-verification
    panel lives with the batch). The rules are in _start_cdp_batch."""
    return _start_cdp_batch(body.paper_ids,
                            idempotency_key=body.idempotency_key)


# ---- phase-9: the human decision panel -------------------------------------
#
# A supported publisher can still refuse a pdf: the page may want a captcha, a
# login, a subscription or a per-article payment - and which one it is only
# becomes visible once the browser is ON that page. So the batch no longer
# fails such a paper silently: it stops, shows what the browser is showing,
# and offers the batch's buttons (skip this paper / stop the batch).
#
# Scopes are deliberate: "skip" means THIS PAPER ONLY. One supplier can serve
# both accessible and paid articles (AIP does), so a per-paper skip must never
# be silently widened to the whole publisher. Widening is an explicit act:
# ticking "记住这篇文献" stores a per-PAPER memory instead: a publisher can
# serve both accessible and paid articles (ScienceDirect, AIP), so a
# supplier-level memory would silently skip the good ones too.

#: how long the panel waits for a human before auto-skipping that ONE paper
_HUMAN_WAIT_S = 600.0
#: a paper may be re-tried after the human touched the browser, but not forever
_MAX_ATTEMPTS = 5
#: where a paper the human skipped is filed (their own convention, created on
#: first use so an empty library works too)
SKIP_GROUP = "不可获取-无权限/需付费"
def _host_of(page: dict) -> str:
    url = (page or {}).get("url") or ""
    parts = url.split("/")
    return parts[2] if len(parts) > 2 else ""


def _describe(downloader) -> dict:
    """Read-only page description, tolerant of downloader stand-ins that do
    not implement it (the gate must never die because the panel wanted
    detail - a panel with less detail still lets the human decide)."""
    probe = getattr(downloader, "probe_page", None)
    if not probe:
        return {}
    try:
        return probe() or {}
    except Exception:
        return {}


def _publisher_of(host: str) -> str:
    """Registered strategy name for a host (the batch's one-confirmation
    scope: sibling hosts of one supplier share it)."""
    from .connectors.cdp_publishers import collect
    s = collect().resolve(host) if host else None
    return s.name if s else (host or "")


def _record_skip(paper_id: int, reason: str, note: str = "",
                 remember: bool = False, kind: str | None = None) -> None:
    """A paper the human skipped: job record + group membership, plus a
    per-PAPER memory when asked ("记住这篇文献", never the publisher). Never
    silent - the paper must be findable again, and the reason must survive."""
    # a paper row can be gone (deleted while the batch ran) and jobs has a
    # foreign key: recording a phantom paper would kill the whole worker, so
    # the bookkeeping only happens while the paper still exists
    if db.paper_row(paper_id):
        db.create_job("download_pdf", paper_id, "skipped_by_user", reason[:500])
        gid = db.group_id_by_name(SKIP_GROUP, create=True)
        if gid:
            db.group_add_papers(gid, [paper_id])
    if remember:
        try:
            db.set_paper_skip(paper_id, kind or "other",
                              (note or reason)[:200], source="panel")
        except (KeyError, ValueError):
            pass


def _open_panel(task_id: int, paper_id: int | None, *, kind: str, stage: str,
                page: dict | None = None, publisher: str = "",
                actions: tuple[str, ...] = ("skip_paper", "cancel"),
                attempts: int = 1, waiting: bool = False) -> None:
    """Publish/refresh the "current paper" card persisted in tasks.state_json.

    `waiting=True` marks the task awaiting_user (human decision) and logs it;
    a routine refresh leaves the item status alone."""
    task = _cdp_task_by_id(int(task_id))
    if not task:
        return
    tid = int(task["id"])
    legacy_bid = task.get("legacy_job_id") or tid
    page = page or {}
    bid = legacy_bid
    wait_s = float(_HUMAN_WAIT_S)
    opened_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    known_skip = db.paper_skip(paper_id) if paper_id else None

    def mut(st):
        pend = st.get("pending")
        if pend and pend.get("paper_id") == paper_id:
            if waiting and paper_id:
                st["items"][paper_id] = "human_verify"
            pend.update({
                "kind": kind, "stage": stage, "attempts": attempts,
                "actions": list(actions),
                "publisher": publisher or pend.get("publisher", ""),
                "host": _host_of(page) or pend.get("host", ""),
                "page": ({k: page.get(k) or "" for k in ("url", "title", "error")}
                         if page else pend.get("page") or {}),
                "known_skip": known_skip,
            })
            return
        row = db.paper_row(paper_id) if paper_id else None
        if waiting and paper_id:
            st["items"][paper_id] = "human_verify"
        st["pending"] = {
            "kind": kind, "paper_id": paper_id,
            "doi": (row or {}).get("doi") or "",
            "title": (row or {}).get("title") or "",
            "publisher": publisher, "host": _host_of(page),
            "stage": stage, "attempts": attempts, "actions": list(actions),
            "page": {k: page.get(k) or "" for k in ("url", "title", "error")},
            "known_skip": known_skip,
            "opened_at": opened_at,
            "decision": None, "request": None, "remember": False,
        }

    _cdp_mutate(tid, mut, event_type="panel_updated" if waiting else None,
                event_message=(f"paper {paper_id} needs a human decision "
                               f"({kind}, stage={stage}, publisher={publisher or '-'}, "
                               f"attempt {attempts})" if waiting else ""),
                event_data={"paper_id": paper_id, "kind": kind,
                            "stage": stage, "waiting": bool(waiting)}
                if waiting else None,
                awaiting=True if waiting else None)
    if waiting:
        tasks_service.set_task_awaiting(
            db, tid, waiting=True,
            awaiting_until=tasks_service.future_iso(wait_s),
            event_message=(f"batch #{bid} paper {paper_id} needs a human decision "
                           f"({kind}, stage={stage}, publisher={publisher or '-'}, "
                           f"attempt {attempts}) - waiting up to {wait_s / 60:.0f} min"))
        _cdp_set_awaiting(tid, True, tasks_service.future_iso(wait_s))
        try:
            _append_batch_log(
                cfg, f"batch #{bid} paper {paper_id} needs a human decision "
                     f"({kind}, stage={stage}, publisher={publisher or '-'}, "
                     f"attempt {attempts}) - waiting up to {wait_s / 60:.0f} min")
        except Exception:
            pass
    _task_manager().wake(tid)


def _close_panel(batch_id: int) -> dict:
    """Drop the panel - only when its paper reached a final state."""
    task = _cdp_task_by_id(int(batch_id))
    if not task:
        return {}
    tid = int(task["id"])
    out: dict = {}

    def mut(st):
        nonlocal out
        out = dict(st.get("pending") or {})
        st["pending"] = None

    _cdp_mutate(tid, mut)
    return out


class _SkipRequested(HumanActionRequested):
    """Raised from the progress callback to unwind a running flow."""

    def __init__(self, action: str):
        super().__init__(action)
        self.action = action


class _RetryRequested(HumanActionRequested):
    """The human dealt with the wall (login / captcha / purchase) and wants
    THIS paper attempted again - the panel's 重试本篇."""


class _TaskLost(Exception):
    """The worker's task was force-finished / recovered; stop without writes."""


def _consume_request(batch_id: int, paper_id: int | None) -> str | None:
    """Read AND clear the human's one-shot request for this paper."""
    task = _cdp_task_by_id(int(batch_id))
    if not task:
        return None
    tid = int(task["id"])
    req: list[str | None] = [None]

    def mut(st):
        pend = st.get("pending") or {}
        if paper_id is not None and pend.get("paper_id") != paper_id:
            return
        r = pend.get("request")
        if r:
            pend["request"] = None
            req[0] = r

    _cdp_mutate(tid, mut)
    return req[0]


def _await_decision(batch_id: int, timeout_s: float | None = None) -> tuple[str, dict]:
    """Block until the human decides; ('timeout', pend) when nobody answers.

    `timeout_s=None` reads the module constant at CALL time.  The decision is
    persisted in the task state so a restarted service can still show the
    pending card; a live worker wakes via the TaskManager event (2s poll
    fallback keeps direct DB writers working too)."""
    import time as _t
    if timeout_s is None:
        timeout_s = _HUMAN_WAIT_S
    task = _cdp_task_by_id(int(batch_id))
    if not task:
        return "cancel", {}
    tid = int(task["id"])
    deadline = _t.time() + float(timeout_s)
    result: tuple[str, dict] = ("timeout", {})
    while _t.time() < deadline:
        task = tasks_service.get_task(db, tid)
        st = _cdp_state_from_json((task.get("state") or {}).get("cdp") or {})
        pend = st.get("pending") or {}
        if task["status"] in tasks_service.TERMINAL_STATUSES:
            return "cancel", pend
        if task.get("cancel_requested") or st.get("cancelled"):
            return "cancel", pend
        if pend.get("decision"):
            action = pend["decision"]
            captured = dict(pend)

            def mut(s2):
                p2 = s2.get("pending") or {}
                p2["decision"] = None
                p2["request"] = None

            _cdp_mutate(tid, mut, awaiting=False)
            try:
                if task["status"] == "awaiting_user":
                    _cdp_set_awaiting(tid, False)
            except Exception:
                pass
            _task_manager().wake(tid)
            return action, captured
        remain = deadline - _t.time()
        if remain <= 0:
            break
        try:
            _task_manager().wait_event(tid, timeout=min(2.0, remain))
        except Exception:
            _t.sleep(min(0.05, remain))
    task = tasks_service.get_task(db, tid)
    if task["status"] == "awaiting_user" and not task.get("cancel_requested"):
        try:
            _cdp_set_awaiting(tid, False)
        except Exception:
            pass
        task = tasks_service.get_task(db, tid)
    st = _cdp_state_from_json((task.get("state") or {}).get("cdp") or {})
    return result[0], (st.get("pending") or {})


def _cdp_gate(batch_id: int, downloader=None):
    """Publisher gate: blocks on the FIRST paper of each PUBLISHER until the
    human confirms, keyed by the REGISTERED STRATEGY NAME - never by raw
    hostname.  State (confirmed publishers, pending card, decisions) is
    persisted in the CDP task."""
    def gate(host: str) -> bool:
        task = _cdp_task_by_id(int(batch_id))
        if not task:
            return False
        tid = int(task["id"])
        st = _cdp_load(task)
        key = _publisher_of(host)
        if key in (st.get("confirmed_domains") or set()):
            return True
        pid = st.get("current")
        stage = (st.get("items") or {}).get(pid) or "打开出版商页面…"
        # mark the item + pending_domain in one transaction BEFORE publishing
        # the panel, so a poll can never see pending_domain with the item still 'opening'
        def mut_pre(s2):
            if pid is not None:
                s2["items"][pid] = "human_verify"
            s2["pending_domain"] = host
            s2["pending_key"] = key
        _cdp_mutate(tid, mut_pre, awaiting=True)
        _open_panel(tid, pid, kind="domain_gate", stage=stage,
                    page=_describe(downloader), publisher=key,
                    actions=("continue", "skip_paper", "cancel"),
                    waiting=True)
        decision, pend = _await_decision(tid)

        def mut_after(s2):
            s2["pending_domain"] = None
            s2["pending_key"] = None
            s2.pop("pending_paper", None)
        _cdp_mutate(tid, mut_after)
        task = tasks_service.get_task(db, tid)
        st2 = _cdp_load(task)
        if st2.get("cancelled") or task.get("cancel_requested"):
            return False
        if decision == "continue":
            def mut_conf(s2):
                s2.setdefault("confirmed_domains", set()).add(key)
            _cdp_mutate(tid, mut_conf)
            _open_panel(tid, pid, kind="running",
                        stage=(st2.get("items") or {}).get(pid) or "下载中…",
                        publisher=key,
                        actions=("retry", "skip_paper", "cancel"))
            return True
        note = pend.get("reason") or ""
        wait_s = float(_HUMAN_WAIT_S)
        reason = (f"人工跳过(进入 {host} 时未确认)" if decision != "timeout"
                  else f"人工未响应({wait_s / 60:.0f} 分钟), 自动跳过本次")
        _record_skip(pid, reason, note,
                     remember=bool(pend.get("remember")),
                     kind=pend.get("skip_kind"))
        def mut_skip(s2):
            s2["skipped_paper"] = pid
        _cdp_mutate(tid, mut_skip)
        return False
    return gate


@v1_router.get("/paper-skips")
def paper_skips() -> dict:
    """Papers the human marked as not obtainable ("记住这篇文献").

    Per paper by design: a publisher can serve both accessible and paid
    articles, so a supplier-level memory would silently skip the good ones."""
    return {"skips": db.paper_skips(), "kinds_allowed": db.SKIP_KINDS}


@v1_router.delete("/paper-skips/{paper_id}")
def paper_skip_delete(paper_id: int) -> dict:
    """Undo: that paper becomes eligible for downloads again."""
    cleared = db.clear_paper_skip(paper_id)
    job_id = db.create_job("paper_skip", paper_id, "done",
                           f"cleared paper skip (cleared={cleared})")
    return {"paper_id": paper_id, "cleared": cleared, "job_id": job_id}


class DecideBody(BaseModel):
    paper_id: int | None = None
    action: str
    remember: bool = False          # 记住的是这一篇文献,不是出版商
    kind: str | None = None         # why it is unobtainable (human's choice)
    reason: str | None = None


@v1_router.post("/cdp/batch/{batch_id}/decide")
def cdp_decide(batch_id: int, body: DecideBody) -> dict:
    """The human's answer to the panel (persisted in the task state)."""
    task = _cdp_task(batch_id)
    if not task:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    tid = int(task["id"])
    st = _cdp_load(task)
    pend = st.get("pending")
    if not pend and body.action != "cancel":
        raise HTTPException(409, "nothing is waiting for a decision")
    if body.action not in ("continue", "retry", "skip_paper", "cancel"):
        raise HTTPException(422, "action must be continue|retry|skip_paper|cancel")
    if pend and body.paper_id is not None and \
            body.paper_id != pend.get("paper_id"):
        raise HTTPException(409, f"waiting on paper {pend.get('paper_id')}, "
                                 f"not {body.paper_id}")
    if pend is None:
        # batch-level stop: no card to answer, just stop everything
        _cdp_mutate(tid,
                    lambda s: s.__setitem__("cancelled", True),
                    event_type="cancel_requested",
                    event_message="batch cancelled by the user from the task panel")
        try:
            _task_manager().request_cancel(tid)
        except Exception:
            pass
        _task_manager().wake(tid)
        job_id = db.create_job("batch_cdp", None, "done",
                               "cancelled by the user from the task panel")
        return {"batch_id": batch_id, "action": "cancel", "job_id": job_id}
    if body.action == "continue" and "continue" not in (pend.get("actions") or []):
        raise HTTPException(422, "this panel does not offer continue")
    remember = bool(body.remember)
    skip_kind = body.kind or "other"
    reason = (body.reason or "").strip()[:200]

    def mut(s):
        p = s.get("pending") or {}
        p["remember"] = remember
        p["skip_kind"] = skip_kind
        if reason:
            p["reason"] = reason
        p["decision"] = body.action
        if body.action in ("retry", "skip_paper", "cancel"):
            p["request"] = body.action
        if body.action == "cancel":
            s["cancelled"] = True

    _cdp_mutate(tid, mut, event_type="panel_decision",
                event_message=f"human decision: {body.action}",
                event_data={"paper_id": pend.get("paper_id"),
                            "action": body.action, "remember": remember})
    if body.action == "cancel":
        try:
            _task_manager().request_cancel(tid)
        except Exception:
            pass
    _task_manager().wake(tid)
    return {"batch_id": batch_id, "paper_id": pend.get("paper_id"),
            "action": body.action, "remember": remember, "kind": skip_kind}


@v1_router.post("/cdp/batch/{batch_id}/confirm-domain")
def cdp_confirm_domain(batch_id: int, body: dict[str, Any]) -> dict:
    """Human confirms one publisher: {domain, ok: true|false}."""
    task = _cdp_task(batch_id)
    if not task:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    tid = int(task["id"])
    st = _cdp_load(task)
    domain = (body.get("domain") or "").strip()
    ok = bool(body.get("ok", True))
    if not domain:
        raise HTTPException(422, "domain required")
    key = st.get("pending_key") or domain

    def mut(s):
        if ok:
            s.setdefault("confirmed_domains", set()).add(key)
        # phase-9 bridge: the older endpoint answers the same panel wait
        p = s.get("pending")
        if p and not p.get("decision"):
            p["decision"] = "continue" if ok else "skip_paper"
            p["skip_kind"] = p.get("skip_kind") or "other"

    _cdp_mutate(tid, mut, event_type="domain_confirmed" if ok else "domain_rejected",
                event_message=f"publisher {key}: {'confirmed' if ok else 'rejected'}",
                event_data={"domain": domain, "publisher": key, "ok": ok})
    _task_manager().wake(tid)
    return {"batch_id": batch_id, "domain": domain, "publisher": key, "ok": ok}


@v1_router.post("/cdp/batch/{batch_id}/cancel")
def cdp_cancel_batch(batch_id: int) -> dict:
    task = _cdp_task(batch_id)
    if not task:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    tid = int(task["id"])
    _cdp_mutate(tid, lambda s: s.__setitem__("cancelled", True),
                event_type="cancel_requested",
                event_message=f"batch cancelled via API (state={task['status']})")
    try:
        _task_manager().request_cancel(tid)
    except Exception:
        pass
    _task_manager().wake(tid)
    return {"batch_id": batch_id, "cancelled": True}


def proxy_pac() -> Response:
    """给 CDP Chrome 的 PAC:proxy_domains 里的出版商走代理,其余一律直连。

    极性是 2026-09-20 定的:机构权限多半按 IP 给,走代理反而丢权限
    (实测同一篇 ASME:走代理 = abstract 页、0 个 PDF 链接;直连 = 全文页)。
    只有 IOP 这类必须代理的出版商才列进 connectors.cdp.proxy_domains。
    必须走 HTTP 提供:Chrome 153 实测忽略 file:// 的 PAC。"""
    return Response(content=proxy_mod.pac_text(cfg),
                    media_type="application/x-ns-proxy-autoconfig")


@v1_router.get("/cdp/batch/{batch_id}/progress")
def cdp_batch_progress(batch_id: int) -> dict:
    task = _cdp_task(batch_id)
    if not task:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    return _cdp_progress_payload(task, batch_id)


def _cdp_batch_run(task_id: int, batch_id: int, paper_ids: list[int],
                  manager) -> None:
    """Worker: one shared visible Chrome, per-paper CDP download, gated.

    All progress/panel state is persisted in the task; cancellation, lease
    loss and recovery checkpoints are observed between papers and during
    stage reports.  On fatal interruption the browser is left running and
    the task becomes ``interrupted`` + ``inspection_required`` (never
    auto re-run; the user inspects and explicitly retries).
    """
    from . import managed_v2 as mv2
    from .connectors import cdp as cdp_mod
    tid = int(task_id)
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        return
    temp_root = tasks_service.task_temp_root(cfg.root, tid)
    downloader = None
    proxy_handle = None
    gate = None
    leave_open = False
    aborted = False
    finished_early = False
    fatal: Exception | None = None

    def _st() -> dict:
        try:
            return _cdp_load(tasks_service.get_task(db, tid))
        except Exception:
            return _new_cdp_state([])

    def _mut(fn, *, event_type=None, event_message="", event_level="info",
             event_data=None):
        return _cdp_mutate(tid, fn, event_type=event_type,
                           event_message=event_message,
                           event_level=event_level, event_data=event_data)

    try:
        try:
            proxy_handle = proxy_mod.ensure_proxy(
                cfg, report=lambda m: _append_batch_log(
                    cfg, f"batch #{batch_id} proxy: {m}"))
            downloader = cdp_mod.CdpDownloader(
                cfg.get("connectors.cdp.chrome_path"),
                cfg.resolve_data_path(
                    cfg.get("connectors.cdp.user_data_dir", "data/cdp_profile")),
                int(cfg.get("connectors.cdp.debug_port", 9222)),
                cfg.get("connectors.cdp.proxy"),
                proxy_mod.pac_url(cfg),
                blocked_domains=cfg.get(
                    "connectors.cdp.unobtainable_domains") or [],
                doi_url_overrides=cfg.get(
                    "connectors.cdp.doi_url_overrides") or {})
            downloader.start()
            gate = (_cdp_gate(tid, downloader)
                    if cfg.get("connectors.cdp.domain_gate", True) else None)
        except Exception as e:
            err_msg = f"chrome start failed: {str(e)[:150]}"
            def mut0(s, _err=err_msg):
                s["state"] = "error"
                s["detail"] = _err
                s["items"] = {int(pid): "error: chrome failed to start"
                              for pid in paper_ids}
            _mut(mut0, event_type="chrome_start_failed",
                 event_message=err_msg, event_level="error")
            _cdp_finish(
                tid, "failed",
                result={"error": err_msg,
                        "items": {str(p): "error: chrome failed to start"
                                  for p in paper_ids}},
                error_code="CHROME_START_FAILED", error_message=err_msg,
                job_status="error", job_detail=err_msg,
                event_message=err_msg, event_level="error",
                worker_id=manager.boot_id)
            finished_early = True
            return

        for pid in paper_ids:
            cp = manager.checkpoint(tid)
            if cp.get("stop"):
                if cp.get("reason") in ("terminal", "lost", "missing"):
                    aborted = True
                    t = cp.get("task") or {}
                    leave_open = bool(t.get("inspection_required")
                                      or t.get("status") == "interrupted")
                    return
                remaining = paper_ids[paper_ids.index(pid):]

                def mut_cancel_rest(s, _rest=remaining):
                    s["cancelled"] = True
                    s["current"] = None
                    for rpid in _rest:
                        s["items"][rpid] = "cancelled"
                _mut(mut_cancel_rest, event_type="batch_cancelled",
                     event_message="remaining papers cancelled")
                break
            st_now = _st()
            if st_now.get("cancelled") or tasks_service.get_task(db, tid).get(
                    "cancel_requested"):
                remaining = paper_ids[paper_ids.index(pid):]

                def mut_cancel_rest2(s, _rest=remaining):
                    s["cancelled"] = True
                    s["current"] = None
                    for rpid in _rest:
                        s["items"][rpid] = "cancelled"
                _mut(mut_cancel_rest2, event_type="batch_cancelled",
                     event_message="remaining papers cancelled")
                break
            row = db.paper_row(pid) or {}
            doi = (row.get("doi") or "").strip()

            def mut_open(s, _pid=pid):
                s["current"] = _pid
                s["items"][_pid] = "opening"

            _mut(mut_open)
            _open_panel(tid, pid, kind="running", stage="打开出版商页面…",
                        actions=("retry", "skip_paper", "cancel"))
            out = temp_root / f"p{pid}"
            try:
                out.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            item_row = db._conn.execute(
                "SELECT id, idempotency_key FROM task_items WHERE task_id=? "
                "AND item_key=?", (tid, str(pid))).fetchone()
            item_id = int(item_row["id"]) if item_row else None
            item_key = (str(item_row["idempotency_key"]) if item_row
                        else f"cdp:{tid}:{pid}")

            def _report(stage: str, _pid: int = pid) -> None:
                cp = manager.checkpoint(tid)
                if cp.get("stop"):
                    if cp.get("reason") in ("terminal", "lost", "missing"):
                        raise _TaskLost(cp.get("reason") or "lost")
                    raise _SkipRequested("cancel")

                def mrep(s, _p=_pid, _stage=stage):
                    s["items"][_p] = _stage
                _mut(mrep)
                req = _consume_request(tid, _pid)
                if req in ("skip_paper", "cancel"):
                    raise _SkipRequested(req)
                if req == "retry":
                    raise _RetryRequested()

            try:
                attempts = 0
                while attempts <= _MAX_ATTEMPTS:
                    attempts += 1
                    _mut(lambda s: s.__setitem__("skipped_paper", None))
                    req = _consume_request(tid, pid)
                    if req in ("skip_paper", "cancel"):
                        raise _SkipRequested(req)
                    try:
                        result = downloader.download_via_doi(
                            doi, out, domain_gate=gate, progress=_report,
                            expect_title=row["title"] or "")
                    except _RetryRequested:
                        def mretry(s, _p=pid):
                            s["items"][_p] = "重试中…"
                        _mut(mretry)
                        continue
                    except _TaskLost:
                        raise
                    except _SkipRequested as skip:
                        pend = _st().get("pending") or {}
                        if skip.action == "cancel":
                            def mskip_cancel(s, _p=pid):
                                s["items"][_p] = "skipped_by_user"
                                s.setdefault("skipped", []).append(_p)
                                s["cancelled"] = True
                                s.setdefault("results", []).append(
                                    {"paper_id": _p,
                                     "status": "skipped_by_user",
                                     "reason": "人工结束整批"})
                            _mut(mskip_cancel, event_type="item_cancelled",
                                 event_message=f"paper {pid}: batch cancelled",
                                 event_level="warn")
                        else:
                            _record_skip(pid, "人工跳过(下载过程中,当前篇)",
                                         pend.get("reason") or "",
                                         remember=bool(pend.get("remember")),
                                         kind=pend.get("skip_kind"))
                            def mskip(s, _p=pid):
                                s["items"][_p] = "skipped_by_user"
                                s.setdefault("skipped", []).append(_p)
                                s.setdefault("results", []).append(
                                    {"paper_id": _p,
                                     "status": "skipped_by_user",
                                     "reason": "人工跳过(下载过程中)"})
                            _mut(mskip, event_type="item_skipped",
                                 event_message=f"paper {pid}: skipped by user",
                                 event_level="warn")
                        break
                    status = result.get("status", "error")
                    if status == "downloaded":
                        # landing is the last mile: direct state update, never
                        # consume a panel request here (#952 paper 355)
                        _mut(lambda s, _p=pid: s["items"].__setitem__(_p, "landing"))
                        cp = manager.checkpoint(tid)
                        if cp.get("stop"):
                            if cp.get("reason") in ("terminal", "lost", "missing"):
                                raise _TaskLost(cp.get("reason") or "lost")
                            _mut(lambda s, _p=pid: s["items"].__setitem__(
                                _p, "cancelled"))
                            break
                        pdf_src = Path(result["pdf_path"])
                        try:
                            inside_tmp = pdf_src.resolve().is_relative_to(
                                temp_root.resolve())
                        except OSError:
                            inside_tmp = False
                        if inside_tmp:
                            try:
                                tasks_service.add_artifact(
                                    db, tid, item_id=item_id, kind="pdf",
                                    scope="task_temp", label="source.pdf",
                                    path=pdf_src, paper_id=pid)
                            except Exception:
                                pass
                        if db.is_v2:
                            from .asset_store import AssetStore
                            rr = AssetStore(cfg, db).redownload(
                                paper_id=pid, source_path=pdf_src,
                                source_ref=f"cdp-batch:{batch_id}:{doi}",
                                idempotency_key=f"cdp:{item_key}",
                                caller_id="cdp-batch")
                            final = Path(str(rr.get("origin_path") or rr["path"]))
                            asset_id = rr.get("asset_id")
                            link_id = rr.get("link_id")
                        else:
                            final = mv2.land_pdf(cfg, db, pid, pdf_src)
                            db.upsert_file(pid, "pdf", final, final.name,
                                           imp.sha256_of(final),
                                           final.stat().st_size, "")
                            db.set_status(pid, pdf_status="available")
                            asset_id = link_id = None
                        try:
                            tasks_service.add_artifact(
                                db, tid, item_id=item_id, kind="pdf",
                                scope="final_asset", label=final.name,
                                path=final, asset_id=asset_id, link_id=link_id,
                                paper_id=pid)
                        except Exception:
                            pass

                        def mdown(s, _p=pid, _final=final):
                            s["items"][_p] = "downloaded"
                            s.setdefault("results", []).append(
                                {"paper_id": _p, "status": "downloaded",
                                 "pdf_path": str(_final)})
                        _mut(mdown, event_type="item_succeeded",
                             event_message=f"paper {pid}: downloaded",
                             event_data={"paper_id": pid, "asset_id": asset_id})
                        try:
                            tasks_service.update_item(
                                db, tid, item_key=str(pid),
                                result={"pdf_path": str(final),
                                        "asset_id": asset_id,
                                        "link_id": link_id},
                                source="cdp", via="cdp")
                        except Exception:
                            pass
                        break
                    if status == "cancelled" and _st().get("skipped_paper") == pid:
                        def mskipgate(s, _p=pid):
                            s["items"][_p] = "skipped_by_user"
                            s.setdefault("skipped", []).append(_p)
                            s.setdefault("results", []).append(
                                {"paper_id": _p,
                                 "status": "skipped_by_user",
                                 "reason": "跳过本篇(出版商门/已记录判定)"})
                        _mut(mskipgate, event_type="item_skipped",
                             event_message=f"paper {pid}: skipped (gate)",
                             event_level="warn")
                        break
                    if status == "cancelled":
                        _mut(lambda s, _p=pid: s["items"].__setitem__(_p, "cancelled"),
                             event_type="item_cancelled",
                             event_message=f"paper {pid}: cancelled",
                             event_level="warn")
                        break
                    late = _consume_request(tid, pid)
                    if late == "skip_paper":
                        pend = _st().get("pending") or {}
                        _record_skip(pid, f"人工跳过({status},点击时本篇刚结束)",
                                     pend.get("reason") or "",
                                     remember=bool(pend.get("remember")),
                                     kind=pend.get("skip_kind"))
                        def mlateskip(s, _p=pid, _status=status):
                            s["items"][_p] = "skipped_by_user"
                            s.setdefault("skipped", []).append(_p)
                            s.setdefault("results", []).append(
                                {"paper_id": _p,
                                 "status": "skipped_by_user",
                                 "reason": f"人工跳过({_status})"})
                        _mut(mlateskip, event_type="item_skipped",
                             event_message=f"paper {pid}: skipped late",
                             event_level="warn")
                        break

                    def mfail(s, _p=pid, _status=status, _result=result,
                              _doi=doi, _row=row):
                        s["items"][_p] = _status
                        s.setdefault("results", []).append(
                            {"paper_id": _p, "status": _status,
                             "reason": (_result.get("reason") or "")[:150]})
                        if _status == "unsupported_publisher":
                            seen = s.setdefault("unsupported_seen", {})
                            host = _result.get("publisher_host") or "unknown"
                            seen.setdefault(host, {
                                "paper_id": _p, "doi": _doi,
                                "title": (_row.get("title") or "")[:90]})
                    _mut(mfail, event_type="item_finished",
                         event_message=f"paper {pid}: {status}",
                         event_data={"paper_id": pid, "status": status,
                                     "via": result.get("via", "-"),
                                     "reason": str(result.get("reason", ""))[:400]})
                    _append_batch_log(
                        cfg, f"batch #{batch_id} paper {pid} ({doi}) "
                             f"status={status} via={result.get('via', '-')} "
                             f"reason={result.get('reason', '')[:400]}")
                    break
            except _TaskLost:
                aborted = True
                try:
                    t = tasks_service.get_task(db, tid)
                    leave_open = bool(t.get("inspection_required")
                                      or t["status"] == "interrupted")
                except Exception:
                    leave_open = True
                return
            except Exception as e:
                import traceback
                tb = traceback.format_exc(limit=8)
                print(f"[cdp-batch #{batch_id}] paper {pid} FAILED:\n{tb}",
                      file=sys.stderr, flush=True)
                _append_batch_log(
                    cfg, f"batch #{batch_id} paper {pid} ({doi}) "
                         f"FAILED:\n{tb}\n{'-'*70}")

                def merr(s, _p=pid, _e=e, _tb=tb):
                    s["items"][_p] = f"error: {str(_e)[:100]}"
                    s.setdefault("results", []).append(
                        {"paper_id": _p, "status": "error",
                         "reason": str(_e)[:150], "traceback": _tb[-700:]})
                _mut(merr, event_type="item_failed",
                     event_message=f"paper {pid}: error {str(e)[:100]}",
                     event_level="error")
            st_after = _st()
            done = sum(
                1 for v in (st_after.get("items") or {}).values()
                if v not in ("queued", "opening", "human_verify")
                and not str(v).startswith(("解析", "下载", "等待", "移入",
                                           "跳转", "打开", "出版商", "landing",
                                           "resolving", "viewing", "重试")))
            _mut(lambda s, _d=done: s.__setitem__("done", _d))
            try:
                if _st().get("state") != "error":
                    with db.tx() as c:
                        c.execute(
                            "UPDATE jobs SET detail=? WHERE id=?",
                            (f"total={len(paper_ids)} done={done} "
                             f"current={st_after.get('current')}", batch_id))
            except Exception as db_e:
                print(f"[cdp-batch #{batch_id}] detail update skipped: {db_e}",
                      file=sys.stderr, flush=True)
            _close_panel(tid)
    except Exception as fatal_err:
        fatal = fatal_err
        import traceback
        tb = traceback.format_exc(limit=8)
        print(f"[cdp-batch #{batch_id}] WORKER DIED:\n{tb}", file=sys.stderr,
              flush=True)
        _append_batch_log(cfg, f"batch #{batch_id} WORKER DIED: "
                               f"{fatal}\n{tb}\n{'-'*70}")

        def mfatal(s):
            for pid in paper_ids:
                v = s["items"].get(pid)
                if v in ("queued", "opening", "human_verify") or (
                        isinstance(v, str) and v.startswith(
                            ("解析", "下载", "等待", "移入", "跳转", "打开",
                             "出版商", "landing", "resolving", "viewing",
                             "重试"))):
                    s["items"][pid] = "worker_died"
            s["state"] = "error"
            s["detail"] = f"worker died: {str(fatal)[:200]}"
            s["cancelled"] = False
        try:
            _mut(mfatal, event_type="worker_died",
                 event_message=f"worker died: {str(fatal)[:200]}",
                 event_level="error")
        except Exception:
            pass
    finally:
        if not aborted and not finished_early:
            try:
                task_end = tasks_service.get_task(db, tid)
            except Exception:
                task_end = {}
            if task_end.get("status") in tasks_service.TERMINAL_STATUSES:
                aborted = True
                leave_open = bool(task_end.get("inspection_required")
                                  or task_end.get("status") == "interrupted")
            st_end = _st()
            cancelled_now = bool(st_end.get("cancelled")
                                 or task_end.get("cancel_requested"))
            if fatal is not None:
                final_status = "interrupted"
                inspection = True
                leave_open = True
                error_code = "WORKER_DIED"
                error_message = st_end.get("detail") or (
                    f"worker died: {str(fatal)[:200]}")
                job_status = "error"
                job_detail = f"worker died: {str(fatal)[:200]}"
            elif st_end.get("state") == "error":
                final_status = "failed"
                inspection = False
                error_code = "CDP_ERROR"
                error_message = st_end.get("detail") or "cdp batch error"
                job_status = "error"
                job_detail = st_end.get("detail") or error_message
            elif cancelled_now:
                final_status = "cancelled"
                inspection = False
                error_code = ""
                error_message = ""
                job_status = "done"
                job_detail = f"total={len(paper_ids)} done={st_end.get('done', 0)}"

                def mdone(s):
                    s["state"] = "done"
                    s["current"] = None
                _mut(mdone)
                st_end = _st()
            else:
                items = tasks_service.list_items(db, tid)
                final_status = _cdp_derive_status(items)
                inspection = False
                error_code = ""
                error_message = ""
                job_status = "done"
                job_detail = f"total={len(paper_ids)} done={st_end.get('done', 0)}"

                def mdone2(s):
                    s["state"] = "done"
                    s["current"] = None
                _mut(mdone2)
                st_end = _st()

            if final_status == "interrupted":
                try:
                    t = tasks_service.get_task(db, tid)
                    if t["status"] == "interrupted" or t.get("inspection_required"):
                        aborted = True
                except Exception:
                    pass
            if not aborted:
                result = {
                    "total": len(paper_ids),
                    "done": int(st_end.get("done") or 0),
                    "items": {str(k): v for k, v in (st_end.get("items") or {}).items()},
                    "skipped": list(st_end.get("skipped") or []),
                    "unsupported_seen": dict(st_end.get("unsupported_seen") or {}),
                    "cancelled": cancelled_now,
                    "interrupted": final_status == "interrupted",
                    "inspection_required": bool(inspection),
                    "error": st_end.get("detail") or "",
                }
                try:
                    final_task = tasks_service.get_task(db, tid)
                except Exception:
                    final_task = {}
                try:
                    _cdp_finish(
                        tid, final_status, result=result,
                        error_code=error_code, error_message=error_message,
                        inspection_required=inspection,
                        cancelled=cancelled_now, job_status=job_status,
                        job_detail=job_detail,
                        event_message=(error_message or
                                       f"cdp batch finished: {final_status}"),
                        event_level="error" if error_code else "info",
                        worker_id=manager.boot_id)
                except Exception:
                    pass
                if final_status == "interrupted":
                    leave_open = True
                try:
                    _write_unsupported_report(cfg, batch_id, st_end)
                except Exception:
                    pass
        if downloader and not leave_open:
            try:
                downloader.stop()
            except Exception:
                pass
        if proxy_handle is not None and not leave_open:
            try:
                proxy_mod.release_proxy(proxy_handle)
            except Exception:
                pass


@v1_router.post("/shutdown")
def api_shutdown() -> dict:
    """User-facing full stop from the app window / API: cancel running batches, kill
    every dedicated-Chrome instance, then exit the server process.

    Closing the browser tab alone leaves uvicorn running (and on a network
    share an unkillable sqlite write can hold the db lock forever) - this
    endpoint is the clean OFF switch.

    Kills only the DEDICATED instances (`*cdp_profile*` in the command
    line); the user's own Chrome is never touched."""
    import threading
    import time as _t

    ctx_now = core_bootstrap.current_context()
    if ctx_now is not None and not getattr(ctx_now, "closed", False):
        try:
            ctx_now.task_manager.cancel_all()
        except Exception:
            pass

    def _stop() -> None:
        _t.sleep(1.5)       # let the HTTP response reach the browser first
        # cancel + bounded wait for background tasks BEFORE closing the
        # database / releasing the lock (os._exit below bypasses lifespan).
        try:
            ctx = core_bootstrap.current_context()
            if ctx is not None and not getattr(ctx, "closed", False):
                ctx.task_manager.cancel_all()
            wait_all_batches(10)
        except Exception:
            pass
        try:
            subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process -Filter "
                 "\"Name='chrome.exe' OR Name='msedge.exe'\" | "
                 "Where-Object { $_.CommandLine -like '*cdp_profile*' } | "
                 "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
                 "-ErrorAction SilentlyContinue }"],
                capture_output=True, timeout=25)
        except Exception:
            pass  # best effort: the dedicated Chrome dies with the console too
        # Close DB + release the write lock (clears data/.lithub.lock JSON)
        # before os._exit, which would otherwise skip every finally block.
        ctx = core_bootstrap.current_context()
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        os._exit(0)

    threading.Thread(target=_stop, daemon=True).start()
    return {"status": "shutting_down",
            "note": "batches cancelled, dedicated Chrome killed, server "
                    "exiting now - you can close this page"}


# ----------------- phase-5: groups / managed library / PDF upload ----------

class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: str = Field("manual", pattern="^(manual|smart|search)$")
    criteria: dict = Field(default_factory=dict)


@v1_router.get("/groups")
def groups_list(kind: str = Query(None, pattern="^(manual|smart|search)$")) -> list[dict]:
    return library_service.list_groups(db, kind)


@v1_router.post("/groups/preview")
def groups_preview(body: dict) -> dict:
    try:
        return {"count": len(db.smart_matches(body, strict=True))}
    except ValueError as e:
        raise HTTPException(422, str(e)) from e


@v1_router.post("/groups")
def groups_create(body: GroupBody) -> dict:
    try:
        return library_service.create_group(db, body.name, body.kind, body.criteria)
    except ValueError as e:
        raise HTTPException(422, str(e))


@v1_router.patch("/groups/{group_id}")
def groups_update(group_id: int, body: dict) -> dict:
    try:
        row = library_service.update_group(db, group_id, body)
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    if row is None:
        raise HTTPException(404, "group not found")
    return row


@v1_router.delete("/groups/{group_id}")
def groups_delete(group_id: int) -> dict:
    ok = library_service.delete_group(db, group_id)
    if not ok:
        raise HTTPException(404, "group not found")
    return {"ok": True, "note": "分组已删除(仅解绑,文献未动)"}


class GroupPapersBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    action: str = Field("add", pattern="^(add|remove)$")


@v1_router.post("/groups/{group_id}/papers")
def groups_papers(group_id: int, body: GroupPapersBody) -> dict:
    res = library_service.group_papers(db, group_id, body.paper_ids, body.action)
    if res is None:
        raise HTTPException(404, "group not found")
    return res


class AdoptBody(BaseModel):
    paper_ids: list[int] | None = None   # None = all papers


@v1_router.post("/library/adopt")
def library_adopt(body: AdoptBody) -> dict:
    """Copy pdf/md assets into the managed library, title-named (idempotent)."""
    return library_service.library_adopt(cfg, db, body.paper_ids)


@v1_router.post("/library/migrate")
def library_migrate() -> dict:
    """Full managed-copy migration (pure disk mirror, no DB row changes)."""
    return library_service.library_migrate(cfg, db)


@v1_router.get("/library/verify")
def library_verify() -> dict:
    """Consistency: title-named copy on disk OR resolvable source for every file."""
    return library_service.library_verify(cfg, db)


@v1_router.post("/import/pdf")
async def import_pdf(files: list[UploadFile] = File(...),
                     enrich: bool = Query(True),
                     operation_key: str | None = Query(None)) -> dict:
    """Upload one or more PDFs -> AssetStore content assets -> paper records.

    Each upload batch is recorded as a persistent ``import_pdf`` task; the
    AssetStore ``operation_key`` idempotency semantics are preserved.
    """
    manager = _task_manager()
    names = [(f.filename or "unnamed.pdf") for f in files[:50]]
    task, reused = tasks_service.create_task(
        db, task_type="import_pdf",
        params={"files": names, "enrich": bool(enrich),
                "operation_key": operation_key},
        items=[{"item_key": f"{i}:{nm}", "item_type": "file"}
               for i, nm in enumerate(names)],
        created_by="api", check_paper_conflict=False)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES and \
            isinstance((task.get("result") or {}).get("results"), list):
        return {"results": task["result"]["results"]}
    started = tasks_service.start_task(db, tid, manager.boot_id)
    try:
        out = await _import_pdf_core(files, enrich, operation_key)
    except Exception as e:
        try:
            tasks_service.finish_task(
                db, tid, "failed",
                result={"error": f"{type(e).__name__}: {e}"},
                worker_id=manager.boot_id, error_code="IMPORT_PDF_FAILED",
                error_message=f"{type(e).__name__}: {e}",
                event_level="error")
        except Exception:
            pass
        raise
    if started.get("started"):
        results = out.get("results") or []
        for i, r in enumerate(results):
            key = f"{i}:{names[i] if i < len(names) else ''}"
            ok = r.get("status") in ("imported", "duplicate_skipped")
            try:
                tasks_service.update_item(
                    db, tid, item_key=key,
                    status="succeeded" if ok else "failed",
                    outcome=str(r.get("status") or ""),
                    reason=str(r.get("error") or ""), result=r,
                    finished=True,
                    event_type="item_succeeded" if ok else "item_failed",
                    event_message=f"{r.get('file')}: {r.get('status')}")
                if r.get("paper_id"):
                    with db.tx() as c:
                        c.execute(
                            "UPDATE task_items SET paper_id=?, active=0 "
                            "WHERE task_id=? AND item_key=?",
                            (int(r["paper_id"]), tid, key))
            except Exception:
                pass
        items_now = tasks_service.list_items(db, tid)
        final_status = tasks_service.derive_terminal_status(items_now)
        tasks_service.finish_task(
            db, tid, final_status,
            result={"results": results, "count": len(results)},
            worker_id=manager.boot_id,
            event_message=f"import_pdf: {len(results)} file(s)")
        try:
            _task_finalize_manifest(tid)
        except Exception:
            pass
    return out


async def _import_pdf_core(files: list[UploadFile],
                           enrich: bool,
                           operation_key: str | None) -> dict:
    """Upload one or more PDFs -> AssetStore content assets -> paper records.

    Schema v2: every upload creates a content-addressed asset
    (``data/library/{asset_id}.pdf``) and a ``paper_assets`` link; title
    changes are metadata-only and never rename/move the file.  Legacy v1
    databases keep the old title-named behaviour until explicitly migrated.
    """
    from . import scanner as sc
    from .importer import sha256_of, enrich_from_remotes, FTS_MD_LIMIT

    results = []
    for idx, up in enumerate(files[:50]):
        name = up.filename or "unnamed.pdf"
        stem = sc.parse_name(Path(name).stem)
        data = await up.read()
        import hashlib
        import uuid as _uuid
        sha = hashlib.sha256(data).hexdigest()
        if db.is_v2:
            from .asset_store import AssetStore
            store = AssetStore(cfg, db)
            op_key = (operation_key if operation_key and len(files) == 1
                      else (f"{operation_key}:{idx}" if operation_key
                            else f"import-pdf:{_uuid.uuid4().hex}"))
            folder = None
            try:
                op = db._conn.execute(
                    "SELECT result_json FROM asset_operations WHERE caller_id=? "
                    "AND operation_type='upload' AND idempotency_key=?",
                    ("import-api", op_key)).fetchone()
                if op:
                    old_pid = (json.loads(op["result_json"] or "{}")
                               .get("paper_id"))
                    if old_pid:
                        prow = db.paper_row(int(old_pid))
                        if prow:
                            folder = prow["folder"]
            except Exception:
                folder = None
            if not folder:
                folder = db.unique_folder_key(Path(name).stem, "pdf-upload")
            upres = store.upload_pdf(
                paper_id=None, folder=folder, import_root="pdf-upload",
                filename=name, data=data, replace=True,
                idempotency_key=op_key, caller_id="import-api",
                source_ref=name)
            pid = int(upres["paper_id"])
            parsed = sc.parse_name(Path(name).stem)
            if parsed.title:
                db.set_field(pid, "title", parsed.title, "filename",
                             parsed.confidence)
            if parsed.year:
                db.set_field(pid, "year", parsed.year, "filename",
                             parsed.confidence)
            enr = {}
            if enrich:
                try:
                    enr = enrich_from_remotes(
                        db, pid,
                        crossref_mailto=cfg.get("connectors.crossref.mailto"),
                        openalex_mailto=cfg.get("connectors.openalex.mailto"))
                except Exception as e:
                    enr = {"error": str(e)[:120]}
            _classify_and_set(pid, Path(name).stem, None)
            if clf.parse_bibtex_filename(Path(name).stem) or \
                    clf.detect_truncation(Path(name).stem):
                _smart_title_fixup(pid, Path(name).stem)
            db.reindex_fts(pid)
            results.append({
                "file": name, "status": "imported", "paper_id": pid,
                "folder": folder, "enrich": enr,
                "asset_id": upres.get("asset_id"),
                "link_id": upres.get("link_id"),
                "sha256": upres.get("sha256"),
                "size": upres.get("size"),
            })
            continue
        # ---- legacy v1 path (unmigrated database) --------------------------
        if db.file_sha_exists(sha, "pdf"):
            results.append({"file": name, "status": "duplicate_skipped"})
            continue
        folder = db.unique_folder_key(Path(name).stem, "pdf-upload")
        from . import managed_v2 as mv2
        # phase-8: uploads land title-named at data/library/{title}.pdf.
        # The paper row must exist first so the title is resolvable.
        pid, created = db.upsert_paper(folder, import_root="pdf-upload")
        parsed0 = sc.parse_name(Path(name).stem)
        if parsed0.title:
            db.set_field(pid, "title", parsed0.title, "filename",
                         parsed0.confidence)
        # scratch write, then land_pdf renames to the (possibly enriched) title
        scratch = cfg.root / "data" / "downloads" / folder
        scratch.mkdir(parents=True, exist_ok=True)
        tmp = scratch / "paper.pdf"
        tmp.write_bytes(data)
        dst = mv2.land_pdf(cfg, db, pid, tmp)
        stat = dst.stat()
        db.upsert_file(pid, "pdf", dst, dst.name, sha, stat.st_size,
                       datetime.now(timezone.utc).isoformat(timespec="seconds"))
        db.set_status(pid, pdf_status="available")
        parsed = sc.parse_name(Path(name).stem)
        if parsed.title:
            db.set_field(pid, "title", parsed.title, "filename",
                         parsed.confidence)
        if parsed.year:
            db.set_field(pid, "year", parsed.year, "filename",
                         parsed.confidence)
        enr = {}
        if enrich:
            try:
                enr = enrich_from_remotes(
                    db, pid,
                    crossref_mailto=cfg.get("connectors.crossref.mailto"),
                    openalex_mailto=cfg.get("connectors.openalex.mailto"))
            except Exception as e:
                enr = {"error": str(e)[:120]}
        _classify_and_set(pid, Path(name).stem, None)
        if clf.parse_bibtex_filename(Path(name).stem) or \
                clf.detect_truncation(Path(name).stem):
            _smart_title_fixup(pid, Path(name).stem)
        # phase-8: the title may have changed (enrich / smart fixup) —
        # re-land so the file name tracks the final title
        try:
            cur = Path(db.get_file(pid, "pdf")["path"])
            if cur.is_file():
                final = mv2.land_pdf(cfg, db, pid, cur)
                if str(final) != str(cur):
                    db.upsert_file(pid, "pdf", final, final.name, sha,
                                   final.stat().st_size, "")
        except Exception:
            pass
        db.reindex_fts(pid)
        results.append({"file": name, "status": "imported", "paper_id": pid,
                        "folder": folder, "enrich": enr})
    db.create_job("import_pdf", None, "done",
                  "; ".join(f"{r['file']}:{r['status']}" for r in results)[:500])
    return {"results": results}


class BatchEnrichBody(BaseModel):
    limit: int = Field(10, ge=1, le=50)


@v1_router.post("/enrich/batch")
def enrich_batch(body: BatchEnrichBody) -> dict:
    """Batch DOI completion recorded as a persistent ``enrich_batch`` task."""
    _task, out = operations_service.run_enrich_batch(
        cfg, db, _task_manager(), body.limit, created_by="api")
    db.create_job("enrich_batch", None, "done",
                  f"attempted={out.get('attempted', 0)} "
                  f"new_dois={out.get('new_dois', 0)}")
    return out


@v1_router.get("/duplicates/files")
def duplicates_files(limit: int = Query(100, ge=1, le=2000)) -> dict:
    """Same-sha256 file groups (byte-identical copies across/inside papers)."""
    return merge_service.duplicate_file_groups(db, limit)


@v1_router.post("/merge/{keep_id}/{drop_id}")
def merge_papers(keep_id: int, drop_id: int) -> dict:
    """Merge drop into keep (human decision). Files move in the DATABASE only;
    originals on disk are untouched; empty fields are filled, never overwritten.
    Recorded as a persistent ``merge`` task (task audit survives the merge)."""
    try:
        _task, result = operations_service.run_merge(
            cfg, db, _task_manager(), keep_id, drop_id, created_by="api")
    except ValueError as e:
        raise HTTPException(422, str(e))
    except KeyError:
        raise HTTPException(404, "paper not found")
    return result


@v1_router.post("/files/{file_id}/status")
def set_file_status(file_id: int, body: dict[str, str]) -> dict:
    """Mark a file row as duplicate/ignored, or restore it to 'indexed'.
    Pure bookkeeping - the file on disk is never touched."""
    status = body.get("status", "")
    try:
        ok = db.set_file_status(file_id, status)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not ok:
        raise HTTPException(404, f"file {file_id} not found")
    return {"file_id": file_id, "status": status}


# ----------------------- citation export (BibTeX / GB-T 7714) ---------------

from . import citations as cite  # noqa: E402


@v1_router.get("/papers/{paper_id}/cite")
def paper_cite(paper_id: int,
               format: str = Query("bibtex", pattern="^(bibtex|gbt7714)$")) -> dict:
    try:
        return papers_service.cite_paper(db, paper_id, format)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


@v1_router.get("/export/citations")
def export_citations(ids: str = Query(..., min_length=1),
                     format: str = Query("bibtex", pattern="^(bibtex|gbt7714)$")):
    """Bulk citation export as a plain-text download."""
    from fastapi.responses import PlainTextResponse
    try:
        id_list = [int(x) for x in ids.split(",") if x.strip()]
    except ValueError:
        raise HTTPException(422, "ids must be comma-separated integers")
    if not id_list:
        raise HTTPException(422, "ids is empty")
    body = papers_service.export_citations(db, id_list, format)
    return PlainTextResponse(body, media_type="text/plain; charset=utf-8",
                             headers={"Content-Disposition":
                                      f'attachment; filename="citations.{format}.txt"'})


# ----------------------------- phase-3: AI layer -----------------------------

from .connectors import ai as ai_mod  # noqa: E402


def _ai_provider() -> ai_mod.AiProvider:
    return ai_mod.AiProvider(
        cfg.get("connectors.ai.base_url",
                "http://127.0.0.1:11434/v1"
                if cfg.get("connectors.ai.provider") == "ollama"
                else "https://open.bigmodel.cn/api/paas/v4"),
        cfg.resolve_data_path(cfg.get("connectors.ai.api_key_file",
                                      "secrets/ai_api_key.txt")),
        cfg.get("connectors.ai.model", "glm-4-flash"),
        provider=cfg.get("connectors.ai.provider", "openai"))


def _ai_guard(paper_id: int | None = None):
    """Honest 501 when AI is not configured; loads md text for paper actions."""
    md_text = None
    if paper_id is not None:
        _paper_or_404(paper_id)
        try:
            p, _f = _resolve_file(paper_id, "md")
            md_text = p.read_text(encoding="utf-8", errors="replace")
        except HTTPException:
            md_text = None  # paper without markdown -> prompts say "insufficient"
    return _ai_provider(), md_text


def _ai_endpoint(paper_id: int | None, kind: str, system: str, user: str,
                 store: bool = False, max_tokens: int = 1024) -> dict:
    try:
        result = ai_mod.run_and_record(db, _ai_provider(), paper_id, kind,
                                       system, user, max_tokens)
    except Exception as e:
        msg = str(e)
        status = 501 if "not configured" in msg.lower() else 502
        raise HTTPException(status, msg)
    if store and paper_id is not None:
        db.save_ai_output(paper_id, kind, result["content"], result["model"])
    return result


@v1_router.get("/ai/status")
def ai_status() -> dict:
    provider = _ai_provider()
    configured = (provider.provider == "ollama"
                  or bool(provider.api_key_file and provider.api_key_file.is_file()))
    host = provider.base_url.split("//")[-1].split("/")[0] if provider.base_url else ""
    return {"configured": configured, "model": provider.model,
            "provider": provider.provider, "provider_host": host,
            "prompt_version": ai_mod.PROMPT_VERSION,
            "stats": db.ai_stats(),
            "note": ("Ollama 本地模式:未运行时调用将如实报错并附安装指引"
                     if provider.provider == "ollama" else
                     ("AI 未配置:创建 secrets/ai_api_key.txt(OpenAI 兼容"
                      " Key),或改 connectors.ai.provider=ollama 用本地免密钥"
                      "模式" if not configured else
                      "知识库问答检索为 FTS(向量索引为后续候选)"))}


@v1_router.post("/ai/{paper_id}/summarize")
def ai_summarize(paper_id: int) -> dict:
    provider, md_text = _ai_guard(paper_id)
    system, user = ai_mod.build_summary_prompt(md_text or "(该文献暂无 Markdown 正文)")
    result = _ai_endpoint(paper_id, "summarize", system, user, store=True)
    # task-order: summary also lands in papers.abstract (source=ai, conf 0.6;
    # provenance rules keep manual/higher-confidence values intact)
    db.set_field(paper_id, "abstract", result["content"], "ai",
                 float(cfg.get("connectors.ai.confidence",
                               ai_mod.DEFAULT_AI_CONFIDENCE)))
    db.reindex_fts(paper_id)
    result["abstract_updated"] = True
    return result


@v1_router.post("/ai/{paper_id}/keypoints")
def ai_keypoints(paper_id: int) -> dict:
    provider, md_text = _ai_guard(paper_id)
    system, user = ai_mod.build_keypoints_prompt(md_text or "(该文献暂无 Markdown 正文)")
    return _ai_endpoint(paper_id, "keypoints", system, user, store=True,
                        max_tokens=1536)


@v1_router.post("/ai/{paper_id}/tags")
def ai_tags(paper_id: int) -> dict:
    provider, md_text = _ai_guard(paper_id)
    system, user = ai_mod.build_tags_prompt(md_text or "(该文献暂无 Markdown 正文)")
    result = _ai_endpoint(paper_id, "tags", system, user, max_tokens=256)
    try:
        tags = ai_mod.parse_tags(result["content"])
    except Exception as e:
        raise HTTPException(502, f"标签解析失败: {e}")
    return {"status": "done", "tags": tags, "model": result["model"],
            "note": "建议标签;点击\"应用\"才会写入文献标签"}


@v1_router.get("/papers/{paper_id}/similar")
def similar_papers(paper_id: int, top: int = Query(5, ge=1, le=20)) -> dict:
    """Top-N similar papers with scores (title/abstract/keywords weighted
    token similarity + same-journal bonus; no external model dependency)."""
    try:
        return papers_service.similar(db, paper_id, top=top)
    except papers_service.PaperNotFound:
        raise HTTPException(404, f"paper {paper_id} not found")


class AiAskBody(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


# registered BEFORE the parameterized {paper_id}/ask route, otherwise
# "/api/ai/kb/ask" is captured as paper_id="kb" -> 422
@v1_router.post("/ai/kb/ask")
def ai_kb_ask(body: AiAskBody) -> dict:
    """Knowledge-base Q&A: FTS top-5 retrieval over all indexed markdown,
    then one AI call with the snippets. Vector index is a future candidate."""
    ids = db.search(body.question)[:5]
    snippets = []
    for pid in ids:
        row = db.paper_row(pid)
        if not row:
            continue
        try:
            p, _f = _resolve_file(pid, "md")
            md = p.read_text(encoding="utf-8", errors="replace")
        except HTTPException:
            md = row.get("abstract") or ""
        snippets.append({"title": row["title"] or row["folder"],
                         "folder": row["folder"],
                         "snippet": md[:ai_mod.MAX_SNIPPET_CHARS].strip()
                         or "(无正文,仅元数据)"})
    if not snippets:
        return {"status": "no_sources",
                "detail": "知识库全文检索未命中任何文献,无法回答;"
                          "可尝试更换关键词"}
    system, user = ai_mod.build_kb_ask_prompt(snippets, body.question)
    result = _ai_endpoint(None, "kb_ask", system, user, max_tokens=1536)
    result["sources"] = [{"title": s["title"], "folder": s["folder"]}
                         for s in snippets]
    return result


@v1_router.post("/ai/{paper_id}/ask")
def ai_ask(paper_id: int, body: AiAskBody) -> dict:
    """Q&A over the paper's markdown - context is the QUESTION-RELEVANT
    chunks (selected locally), and the used chunks are returned as citations."""
    provider, md_text = _ai_guard(paper_id)
    chunks = (ai_mod.select_relevant_chunks(md_text, body.question)
              if md_text else [])
    system, user = ai_mod.build_ask_prompt(chunks, body.question)
    result = _ai_endpoint(paper_id, "ask", system, user, max_tokens=1536)
    result["snippets"] = [c[:160] for c in chunks]
    return result


# ------------------------- 2.0-b2 tasks / tools API -----------------------

def _principal(request: Request) -> dict:
    p = getattr(request.state, "principal", None)
    if not p or not p.get("client_id"):
        raise HTTPException(401, "auth_required")
    return p


def _ctx_or_503():
    try:
        return core_bootstrap.require_context()
    except core_bootstrap.BootstrapError as e:
        raise HTTPException(e.status_code or 503, str(e))


# ---- auth handshakes (UI session / CLI TTY proof) ----
@v1_router.post("/auth/ui-sessions")
def auth_ui_session(request: Request) -> dict:
    p = _principal(request)
    if p.get("credential_type") != "desktop_owner":
        raise HTTPException(403, "only desktop_owner may open a UI session")
    ctx = _ctx_or_503()
    res = ctx.ui_sessions.issue(p["client_id"], "desktop_owner")
    return {"ok": True, "credential_type": "desktop_owner", **res}


class CliTtyBeginBody(BaseModel):
    request_id: str | None = None


class CliTtyCompleteBody(BaseModel):
    proof_id: str
    response: str
    request_id: str | None = None


@v1_router.post("/auth/cli-tty/begin")
def auth_cli_tty_begin(body: CliTtyBeginBody, request: Request) -> dict:
    p = _principal(request)
    if p.get("credential_type") != "cli_owner":
        raise HTTPException(403, "only cli_owner may begin a CLI TTY proof")
    ctx = _ctx_or_503()
    res = ctx.cli_tty.begin(p["client_id"], request_id=body.request_id)
    return {"ok": True, **res}


@v1_router.post("/auth/cli-tty/complete")
def auth_cli_tty_complete(body: CliTtyCompleteBody, request: Request) -> dict:
    p = _principal(request)
    if p.get("credential_type") != "cli_owner":
        raise HTTPException(403, "only cli_owner may complete a CLI TTY proof")
    ctx = _ctx_or_503()
    res = ctx.cli_tty.complete(body.proof_id, body.response,
                               client_id=p["client_id"],
                               request_id=body.request_id)
    if not res.get("ok"):
        raise ToolError("cli_tty_invalid",
                        f"CLI TTY proof rejected ({res.get('reason')})",
                        status_code=403, details={"reason": res.get("reason")})
    return {"ok": True, **res}


# ---- persistent tasks API ----
class TaskCreateBody(BaseModel):
    task_type: str
    params: dict[str, Any] = Field(default_factory=dict)
    paper_ids: list[int] | None = None
    idempotency_key: str | None = None


class TaskRetryBody(BaseModel):
    item_ids: list[int] | None = None
    inspection_acknowledged: bool = False
    idempotency_key: str | None = None


class TaskCleanupBody(BaseModel):
    force: bool = False


REGISTERED_TASK_TYPES = (
    "convert_md", "acquire", "acquire_legacy", "cdp_batch",
    "import_folder", "enrich_batch", "index_rebuild", "merge", "merge_undo",
)


@v1_router.get("/tasks")
def tasks_list(status: str | None = None, task_type: str | None = None,
               paper_id: int | None = None, legacy_job_id: int | None = None,
               limit: int = Query(50, ge=1, le=500),
               offset: int = Query(0, ge=0)) -> dict:
    st = None
    if status:
        st = [s.strip() for s in status.split(",") if s.strip()]
        st = st if len(st) > 1 else (st[0] if st else None)
    rows = tasks_service.list_tasks(
        db, status=st, task_type=task_type, paper_id=paper_id,
        legacy_job_id=legacy_job_id, limit=limit, offset=offset)
    return {"tasks": rows, "count": len(rows), "limit": limit,
            "offset": offset}


def _task_paper_ids(params: dict, *, field: str = "paper_ids") -> list[int]:
    raw = params.get(field)
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise tasks_service.TaskInvalid(f"{field} must be an array of integers")
    out: list[int] = []
    for x in raw:
        if isinstance(x, bool):
            raise tasks_service.TaskInvalid(f"{field} must contain integers")
        if isinstance(x, int):
            out.append(int(x))
        elif isinstance(x, str) and x.strip().lstrip("-").isdigit():
            out.append(int(x.strip()))
        else:
            raise tasks_service.TaskInvalid(f"{field} must contain integers")
    return out


def _task_int(params: dict, key: str) -> int:
    raw = params.get(key)
    if isinstance(raw, bool):
        raise tasks_service.TaskInvalid(f"{key} must be an integer")
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise tasks_service.TaskInvalid(f"{key} must be an integer")


def _run_index_rebuild_sync(params: dict, *, created_by: str = "api") -> dict:
    pids = _task_paper_ids(params)
    raw_aids = params.get("asset_ids") or []
    if not isinstance(raw_aids, list):
        raise tasks_service.TaskInvalid("asset_ids must be an array")
    aids = [str(x) for x in raw_aids if str(x).strip()]
    if not pids and not aids:
        raise tasks_service.TaskInvalid(
            "index_rebuild needs paper_ids or asset_ids")
    # validate paper ids exist before inserting items (FK)
    valid_pids = []
    missing = []
    for pid in dict.fromkeys(pids):
        if db.paper_row(pid):
            valid_pids.append(pid)
        else:
            missing.append(pid)
    if missing:
        raise tasks_service.TaskInvalid(
            f"paper(s) not found: {missing}", details={"missing": missing})
    for aid in aids:
        if not db._conn.execute("SELECT 1 FROM assets WHERE asset_id=?",
                                (aid,)).fetchone():
            raise tasks_service.TaskInvalid(
                f"asset not found: {aid}",
                details={"missing_assets": [aid]})
    items = ([{"item_key": f"paper:{pid}", "paper_id": pid,
               "item_type": "paper"} for pid in valid_pids]
             + [{"item_key": f"asset:{aid}", "item_type": "asset"}
                for aid in dict.fromkeys(aids)])
    task, reused = tasks_service.create_task(
        db, task_type="index_rebuild",
        params={"paper_ids": valid_pids, "asset_ids": list(dict.fromkeys(aids))},
        items=items, created_by=created_by)
    tid = int(task["id"])
    if reused and task["status"] in tasks_service.TERMINAL_STATUSES:
        return tasks_service.get_task(db, tid, include_items=True)
    manager = _task_manager()
    started = tasks_service.start_task(db, tid, manager.boot_id)
    if not started.get("started"):
        return tasks_service.get_task(db, tid, include_items=True)
    try:
        for it in tasks_service.list_items(db, tid):
            if manager.should_stop(tid):
                break
            key = it["item_key"]
            try:
                if key.startswith("paper:"):
                    r = db.rebuild_paper_body(int(it["paper_id"]), cfg=cfg,
                                              root=cfg.root)
                    tasks_service.update_item(
                        db, tid, item_key=key, status="succeeded",
                        outcome=str(r.get("status") or "rebuilt"), result=r,
                        finished=True, event_type="item_succeeded",
                        event_message=f"paper {it['paper_id']} index rebuilt")
                else:
                    aid = key.split(":", 1)[1]
                    r = db.validate_asset(aid, cfg=cfg, root=cfg.root,
                                          fanout=True)
                    ok = bool(r.get("ok", True))
                    tasks_service.update_item(
                        db, tid, item_key=key,
                        status="succeeded" if ok else "failed",
                        outcome="validated" if ok else "error",
                        reason=str(r.get("error") or ""), result=r,
                        finished=True, event_type="item_succeeded" if ok
                        else "item_failed",
                        event_message=f"asset {aid} validated ok={ok}")
            except Exception as e:
                tasks_service.update_item(
                    db, tid, item_key=key, status="failed", outcome="error",
                    reason=f"{type(e).__name__}: {e}", finished=True,
                    event_type="item_failed",
                    event_message=f"{key}: {type(e).__name__}: {e}",
                    event_level="error")
    finally:
        items_now = tasks_service.list_items(db, tid)
        final_status = tasks_service.derive_terminal_status(items_now)
        tasks_service.finish_task(
            db, tid, final_status,
            result={"rebuilt": sum(1 for i in items_now
                                   if i["status"] == "succeeded"),
                    "failed": sum(1 for i in items_now
                                  if i["status"] == "failed")},
            worker_id=manager.boot_id,
            event_message=f"index rebuild finished: {final_status}")
        try:
            _task_finalize_manifest(tid)
        except Exception:
            pass
    return tasks_service.get_task(db, int(tid), include_items=True)


RETRYABLE_TASK_TYPES = ("acquire", "acquire_legacy", "convert_md", "cdp_batch")


def _retry_task_impl(orig: dict, body: TaskRetryBody,
                     created_by: str) -> dict:
    orig_id = int(orig["id"])
    if orig["status"] in tasks_service.ACTIVE_STATUSES:
        raise tasks_service.TaskConflict(
            f"task {orig_id} is still active ({orig['status']}); cancel it first",
            code="TASK_ACTIVE", details={"status": orig["status"]})
    if orig.get("inspection_required") and not body.inspection_acknowledged:
        raise tasks_service.TaskInspectionRequired(
            f"task {orig_id} requires human inspection before retrying; "
            "pass inspection_acknowledged=true to confirm you inspected the "
            "browser/pending state",
            details={"task_id": orig_id, "inspection_required": True})
    items = tasks_service.list_items(db, orig_id)
    if body.item_ids:
        wanted = {int(x) for x in body.item_ids}
        selected = [it for it in items if int(it["id"]) in wanted]
        if len(selected) != len(wanted):
            raise tasks_service.TaskInvalid(
                "unknown item_ids for this task",
                details={"requested": sorted(wanted),
                         "items": [int(it["id"]) for it in items]})
    else:
        selected = [it for it in items
                    if it["status"] in ("failed", "interrupted", "cancelled",
                                        "expired", "queued")
                    and it.get("outcome") != "skipped_by_user"]
    if not selected:
        raise tasks_service.TaskConflict(
            "task has no retryable items", code="TASK_NO_RETRYABLE_ITEMS",
            details={"task_id": orig_id})
    ttype = orig["task_type"]
    if ttype == "acquire_plan":
        params = orig["params"]
        resp = _acquisition_plan(params["chains"],
            [int(it["paper_id"]) for it in selected if it.get("paper_id")],
            params.get("convert", False), body.idempotency_key, created_by, orig_id)
        return tasks_service.get_task(db, resp["task_id"], include_items=True)
    if ttype not in RETRYABLE_TASK_TYPES:
        raise tasks_service.TaskConflict(
            f"task_type {ttype!r} does not support retry",
            code="TASK_RETRY_UNSUPPORTED",
            details={"task_type": ttype})
    if ttype == "cdp_batch":
        pids = [int(it["paper_id"]) for it in selected
                if it.get("paper_id") is not None]
        if not pids:
            raise tasks_service.TaskConflict(
                "no paper items to retry", code="TASK_NO_RETRYABLE_ITEMS")
        resp = _start_cdp_batch(pids, idempotency_key=body.idempotency_key,
                                retry_of_task_id=orig_id,
                                created_by=created_by)
        tid = resp.get("task_id")
        if not tid:
            raise tasks_service.TaskInvalid(
                "no eligible papers to retry", details=resp)
        task = tasks_service.get_task(db, int(tid), include_items=True)
        task["reused"] = bool(resp.get("reused"))
        return task
    selected_pids = [int(it["paper_id"]) for it in selected
                     if it.get("paper_id") is not None]
    params = dict(orig.get("params") or {})
    if "paper_ids" in params and selected_pids:
        wanted_pids = {int(x) for x in selected_pids}
        params["paper_ids"] = [int(x) for x in (params.get("paper_ids") or [])
                               if int(x) in wanted_pids]
    new_items = []
    for it in selected:
        new_items.append({
            "item_key": it["item_key"],
            "item_type": it.get("item_type") or "item",
            "paper_id": it.get("paper_id"),
            "status": "queued",
            "attempts": 0,
            "retry_count": int(it.get("retry_count") or 0) + 1,
            "max_attempts": int(it.get("max_attempts") or 3),
            "idempotency_key": it.get("idempotency_key") or
            f"{ttype}:{orig_id}:{it['item_key']}",
        })
    legacy_job = None
    if ttype == "convert_md":
        legacy_job = {
            "kind": "batch_convert", "status": "running",
            "detail": f"total={len(selected_pids)} done=0",
            "state": _make_convert_state(selected_pids)}
    elif ttype == "acquire_legacy":
        legacy_job = {
            "kind": "batch_acquire", "status": "running",
            "detail": f"total={len(selected_pids)} done=0",
            "state": {"total": len(selected_pids), "done": 0,
                      "current": None,
                      "items": {str(p): "queued" for p in selected_pids},
                      "state": "running", "cancelled": False}}
    new_task, reused = tasks_service.create_task(
        db, task_type=ttype, params=params, items=new_items,
        idempotency_key=body.idempotency_key, created_by=created_by,
        retry_of_task_id=orig_id, legacy_job=legacy_job,
        check_paper_conflict=True)
    tid = int(new_task["id"])
    if reused:
        task = tasks_service.get_task(db, tid, include_items=True)
        task["reused"] = True
        return task
    batch_id = new_task.get("legacy_job_id") or tid
    manager = _task_manager()
    if ttype == "convert_md":
        manager.spawn(tid, _run_convert_task,
                      args=(tid, batch_id, selected_pids, manager),
                      name=f"convert-{batch_id}")
    elif ttype == "acquire":
        from . import acquire
        chain_name = params.get("chain") or "multisource"
        chain = acquire.get(chain_name, cfg)
        if chain is None:
            tasks_service.finish_task(
                db, tid, "failed", result={"error": "chain not found"},
                error_code="CHAIN_NOT_FOUND",
                error_message=f"unknown acquisition chain {chain_name!r}",
                worker_id=manager.boot_id)
            raise tasks_service.TaskInvalid(
                f"unknown acquisition chain {chain_name!r}")
        from .acquire import runner as _acquire_runner
        _acquire_runner.launch_task(
            tid, chain, cfg, db, skip_group=SKIP_GROUP,
            convert_hook=_convert_one if params.get("convert") else None,
            log=lambda text: _append_batch_log(cfg, text), manager=manager)
    elif ttype == "acquire_legacy":
        manager.spawn(tid, _acquire_batch_run,
                      args=(tid, batch_id, selected_pids,
                            bool(params.get("convert")), manager),
                      name=f"acquire-legacy-{batch_id}")
    return tasks_service.get_task(db, int(tid), include_items=True)


@v1_router.post("/tasks")
def tasks_create(body: TaskCreateBody, request: Request) -> dict:
    principal = _principal(request)
    created_by = str(principal["client_id"])
    ttype = (body.task_type or "").strip()
    if ttype not in REGISTERED_TASK_TYPES:
        raise tasks_service.TaskInvalid(
            f"unsupported task_type {ttype!r}; registered: "
            + ", ".join(REGISTERED_TASK_TYPES))
    params = dict(body.params or {})
    if body.paper_ids is not None and "paper_ids" not in params:
        params["paper_ids"] = list(body.paper_ids)
    ikey = body.idempotency_key or params.get("idempotency_key")
    task_id: int | None = None
    reused = False
    if ttype == "convert_md":
        pids = _task_paper_ids(params)
        if not pids or len(pids) > 50:
            raise tasks_service.TaskInvalid(
                "convert_md needs 1..50 paper_ids")
        resp = _start_convert_task_batch(pids, idempotency_key=ikey,
                                         created_by=created_by)
        task_id = resp.get("task_id")
        reused = bool(resp.get("reused"))
    elif ttype == "acquire":
        pids = _task_paper_ids(params)
        if not pids:
            raise tasks_service.TaskInvalid("acquire needs paper_ids")
        if "chains" in params:
            if params.get("chain"):
                raise tasks_service.TaskInvalid("请只指定 chain 或 chains")
            resp = _acquisition_plan(params["chains"], pids,
                                     bool(params.get("convert", False)), ikey, created_by)
        elif params.get("chain"):
            resp = _start_chain_batch(AcquireBatchBody(
                paper_ids=pids, convert=bool(params.get("convert", False)),
                chain=str(params.get("chain")), idempotency_key=ikey),
                created_by=created_by)
        else:
            resp = _start_legacy_acquire_batch(
                pids, bool(params.get("convert", False)),
                idempotency_key=ikey, created_by=created_by)
        task_id = resp.get("task_id")
        reused = bool(resp.get("reused"))
    elif ttype == "acquire_legacy":
        pids = _task_paper_ids(params)
        if not pids:
            raise tasks_service.TaskInvalid("acquire_legacy needs paper_ids")
        resp = _start_legacy_acquire_batch(
            pids, bool(params.get("convert", False)), idempotency_key=ikey,
            created_by=created_by)
        task_id = resp.get("task_id")
        reused = bool(resp.get("reused"))
    elif ttype == "cdp_batch":
        pids = _task_paper_ids(params)
        if not pids:
            raise tasks_service.TaskInvalid("cdp_batch needs paper_ids")
        resp = _start_cdp_batch(pids, idempotency_key=ikey,
                                created_by=created_by)
        task_id = resp.get("task_id")
        reused = bool(resp.get("reused"))
        if not task_id:
            raise tasks_service.TaskInvalid(
                "no eligible papers for cdp_batch", details=resp)
    elif ttype == "import_folder":
        root = str(params.get("root") or "").strip()
        if not root:
            raise tasks_service.TaskInvalid("import_folder needs params.root")
        enrich = params.get("enrich")
        if enrich is None:
            enrich = bool(cfg.get("import_defaults.enrich", True))
        task, _rdict = operations_service.queue_import_folder(
            cfg, db, _task_manager(), root, bool(enrich),
            idempotency_key=ikey, created_by=created_by)
        task_id = int(task["id"])
        reused = bool(_rdict.get("reused"))
    elif ttype == "enrich_batch":
        lim = _task_int({"limit": params.get("limit", 10)}, "limit")
        if lim < 1 or lim > 50:
            raise tasks_service.TaskInvalid("enrich_batch limit must be 1..50")
        task, _out = operations_service.run_enrich_batch(
            cfg, db, _task_manager(), lim, idempotency_key=ikey,
            created_by=created_by)
        task_id = int(task["id"])
    elif ttype == "index_rebuild":
        task = _run_index_rebuild_sync(params, created_by=created_by)
        task_id = int(task["id"])
        return task
    elif ttype == "merge":
        keep = params.get("keep_id")
        drop = params.get("drop_id")
        if keep is None or drop is None:
            raise tasks_service.TaskInvalid("merge needs keep_id and drop_id")
        keep = _task_int({"keep_id": keep}, "keep_id")
        drop = _task_int({"drop_id": drop}, "drop_id")
        try:
            task, _res = operations_service.run_merge(
                cfg, db, _task_manager(), keep, drop,
                idempotency_key=ikey, created_by=created_by)
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        task_id = int(task["id"])
    elif ttype == "merge_undo":
        mid = params.get("merge_log_id")
        if mid is None:
            raise tasks_service.TaskInvalid("merge_undo needs merge_log_id")
        mid = _task_int({"merge_log_id": mid}, "merge_log_id")
        try:
            task, _res = operations_service.run_undo_merge(
                cfg, db, _task_manager(), mid, idempotency_key=ikey,
                created_by=created_by)
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(409, str(e))
        task_id = int(task["id"])
    task = tasks_service.get_task(db, int(task_id), include_items=True)
    task["reused"] = bool(reused)
    return task


@v1_router.get("/tasks/{task_id}")
def tasks_show(task_id: int) -> dict:
    task = tasks_service.get_task(db, int(task_id), include_items=True)
    return task


@v1_router.get("/tasks/{task_id}/items")
def tasks_items(task_id: int) -> dict:
    items = tasks_service.list_items(db, int(task_id))
    return {"task_id": int(task_id), "items": items, "count": len(items)}


@v1_router.get("/tasks/{task_id}/events")
def tasks_events(task_id: int, after_id: int = 0,
                 limit: int = Query(200, ge=1, le=1000)) -> dict:
    events = tasks_service.list_events(db, int(task_id), after_id=after_id,
                                       limit=limit)
    return {"task_id": int(task_id), "events": events, "count": len(events)}


@v1_router.get("/tasks/{task_id}/result")
def tasks_result(task_id: int) -> dict:
    return tasks_service.get_task_result(db, int(task_id))


@v1_router.get("/tasks/{task_id}/artifacts")
def tasks_artifacts(task_id: int) -> dict:
    arts = tasks_service.list_artifacts(db, int(task_id))
    return {"task_id": int(task_id), "artifacts": arts, "count": len(arts)}


@v1_router.post("/tasks/{task_id}/cancel")
def tasks_cancel(task_id: int) -> dict:
    task = tasks_service.get_task(db, int(task_id))
    if task["status"] in tasks_service.TERMINAL_STATUSES:
        raise tasks_service.TaskConflict(
            f"task {task_id} is already {task['status']}",
            code="TASK_NOT_ACTIVE", details={"status": task["status"]})
    res = _task_manager().request_cancel(int(task_id))
    return {"task_id": int(task_id), "status": res.get("status"),
            "state": res.get("state"),
            "immediate": bool(res.get("immediate")),
            "cancelled": bool(res.get("immediate")),
            "cancel_requested": True}


@v1_router.post("/tasks/{task_id}/retry")
def tasks_retry(task_id: int, body: TaskRetryBody, request: Request) -> dict:
    principal = _principal(request)
    orig = tasks_service.get_task(db, int(task_id))
    return _retry_task_impl(orig, body, str(principal["client_id"]))


@v1_router.post("/tasks/{task_id}/cleanup")
def tasks_cleanup(task_id: int, body: TaskCleanupBody | None = None) -> dict:
    force = bool(body.force) if body is not None else False
    return tasks_service.cleanup_task(db, int(task_id), cfg.root, force=force)


# ---- AI tools API ----
class ToolCallBody(BaseModel):
    arguments: Any = None
    batch: list[Any] | None = None
    idempotency_key: str | None = None


class ToolConfirmBody(BaseModel):
    decision: str = "approve"
    reason: str = ""


class ToolExecuteBody(BaseModel):
    execution_token: str | None = None
    arguments: Any = None
    batch: list[Any] | None = None


@v1_router.get("/tools")
def tools_list() -> dict:
    tools = ai_tools_service.list_tools()
    return {"tools": tools, "count": len(tools),
            "policy": ai_tools_service.policy(cfg)}


@v1_router.get("/tools/requests")
def tools_requests_list(status: str | None = None, caller_id: str | None = None,
                        limit: int = Query(100, ge=1, le=1000)) -> dict:
    ctx = _ctx_or_503()
    rows = ai_tools_service.list_requests(
        ctx, status=status, caller_id=caller_id, limit=limit)
    return {"requests": rows, "count": len(rows)}


@v1_router.get("/tools/requests/{request_id}")
def tools_requests_get(request_id: str) -> dict:
    ctx = _ctx_or_503()
    return ai_tools_service.get_request(ctx, request_id)


@v1_router.post("/tools/requests/{request_id}/confirm")
def tools_requests_confirm(request_id: str, body: ToolConfirmBody,
                           request: Request) -> dict:
    principal = _principal(request)
    ctx = _ctx_or_503()
    return ai_tools_service.confirm_request(
        ctx, principal, request_id, decision=body.decision,
        reason=body.reason,
        ui_session_token=request.headers.get("x-lithub-ui-session"),
        cli_tty_token=request.headers.get("x-lithub-cli-tty"))


@v1_router.post("/tools/requests/{request_id}/execute")
def tools_requests_execute(request_id: str, body: ToolExecuteBody,
                           request: Request) -> dict:
    principal = _principal(request)
    ctx = _ctx_or_503()
    fields = getattr(body, "model_fields_set", set()) or set()
    arguments = body.arguments if ("arguments" in fields or "batch" in fields) else None
    batch = body.batch if "batch" in fields else None
    return ai_tools_service.execute_request(
        ctx, principal, request_id, execution_token=body.execution_token,
        arguments=arguments, batch=batch)


@v1_router.get("/tools/{tool_name}/schema")
def tools_schema(tool_name: str) -> dict:
    return ai_tools_service.get_tool_schema(tool_name)


@v1_router.post("/tools/{tool_name}/preview")
def tools_preview(tool_name: str, body: ToolCallBody,
                  request: Request) -> dict:
    principal = _principal(request)
    ctx = _ctx_or_503()
    return ai_tools_service.preview_tool(
        ctx, principal, tool_name, body.arguments, batch=body.batch,
        idempotency_key=body.idempotency_key)


@v1_router.post("/tools/{tool_name}/call")
def tools_call(tool_name: str, body: ToolCallBody, request: Request) -> dict:
    principal = _principal(request)
    ctx = _ctx_or_503()
    return ai_tools_service.call_tool(
        ctx, principal, tool_name, body.arguments, batch=body.batch,
        idempotency_key=body.idempotency_key)


# ----------------------------- v1 public endpoints ------------------------

@v1_router.get("/health")
def health() -> dict:
    """Public liveness plus identity for safe desktop attachment."""
    import hashlib
    from .core.bootstrap import current_context
    ctx = current_context()
    root_key = hashlib.sha256(
        str(ctx.root.resolve()).casefold().encode("utf-8")).hexdigest() if ctx else ""
    db_key = hashlib.sha256(
        str(ctx.db_path.resolve()).casefold().encode("utf-8")).hexdigest() if ctx else ""
    return {"status": "ok", "service": "LiteratureHub",
            "version": PRODUCT_VERSION, "protocol": "1",
            "boot_id": ctx.boot_id if ctx else "",
            "root_key": root_key, "db_key": db_key}


@v1_router.get("/version")
def api_version() -> dict:
    """Public version axes: product / api / schema / config / protocol."""
    return version_info()


# ----------------------------- client management -------------------------

class ClientCreateBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] | None = None


def _require_owner(request: Request) -> None:
    principal = getattr(request.state, "principal", None)
    if not principal or principal.get("credential_type") not in (
            "desktop_owner", "cli_owner"):
        raise HTTPException(403, "此操作需要本机所有者凭据")


@v1_router.post("/library/backup")
def backup_library(request: Request, body: dict) -> dict:
    from .maintenance import create_backup
    _require_owner(request)
    destination = Path(body.get("destination") or "")
    if not destination.is_absolute() or not destination.is_dir():
        raise HTTPException(400, "请选择已有的备份目录")
    with db._lock:
        return create_backup(db.path, root=cfg.root, cfg=cfg, backup_dir=destination,
                             include_assets=True, allow_real_data=True)


@v1_router.post("/library/quality")
def library_quality(request: Request, body: dict) -> dict:
    from .services.quality import inspect_library
    _require_owner(request)
    return inspect_library(db, cfg, deep=body.get("deep") is not False)


@v1_router.post("/library/portable")
def library_portable(request: Request, body: dict) -> dict:
    from .services.portable import export_portable
    _require_owner(request)
    target = body.get("target")
    if not isinstance(target, str) or not Path(target).is_absolute():
        raise HTTPException(400, "请选择新副本的绝对路径")
    dry = body.get("dry_run") is not False
    plan = body.get("plan_id") or ""
    if not dry and (not isinstance(plan, str) or not plan):
        raise HTTPException(409, "请先预检并确认换机清单")
    return export_portable(db, target, cfg=cfg, root=cfg.root, dry_run=dry, plan_id=plan)


@v1_router.post("/acquire/preflight/check")
def acquire_preflight(request: Request, body: dict) -> dict:
    from .services.acquisition import preflight
    _require_owner(request)
    ids = body.get("paper_ids")
    if not isinstance(ids, list) or len(ids) > 500 or any(
            type(n) is not int or n <= 0 for n in ids):
        raise HTTPException(422, "请选择至多 500 篇文献")
    return preflight(db, cfg, ids)


@v1_router.get("/library/external")
def library_external(request: Request, probe: bool = True) -> dict:
    from .services.external_links import external_assets
    _require_owner(request)
    return external_assets(db, cfg=cfg, root=cfg.root, probe=probe)


def _link_ids(body):
    ids = body.get("asset_ids")
    if ids is not None and (not isinstance(ids, list) or any(
            not isinstance(a, str) or not a for a in ids)):
        raise HTTPException(400, "asset_ids 必须是文件标识列表")
    return ids


@v1_router.post("/library/external/check")
def check_library_external(request: Request, body: dict) -> dict:
    from .services.external_links import external_assets
    _require_owner(request)
    try:
        return external_assets(db, cfg=cfg, root=cfg.root, probe=True, asset_ids=_link_ids(body))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@v1_router.post("/library/relocate")
def library_relocate(request: Request, body: dict) -> dict:
    from .services.external_links import relocate_external_assets
    _require_owner(request)
    old, new = body.get("old_root"), body.get("new_root")
    if not all(isinstance(p, str) and Path(p).is_absolute() for p in (old, new)):
        raise HTTPException(400, "请选择原目录和新目录")
    dry = body.get("dry_run") is not False
    if not dry and not body.get("plan_id"):
        raise HTTPException(409, "必须先预览，再携带预览返回的 plan_id 提交。")
    return relocate_external_assets(db, old, new, cfg=cfg, root=cfg.root,
                                    dry_run=dry, asset_ids=_link_ids(body),
                                    verified_only=body.get("verified_only") is True,
                                    plan_id=body.get("plan_id"))


@v1_router.get("/clients")
def clients_list(request: Request) -> dict:
    _require_owner(request)
    from .auth import clients as clients_mod
    rows = clients_mod.list_clients(db)
    return {"clients": rows, "count": len(rows)}


@v1_router.post("/clients")
def clients_create(body: ClientCreateBody, request: Request) -> dict:
    _require_owner(request)
    from .auth import clients as clients_mod
    return clients_mod.create_client(db, name=body.name, scopes=body.scopes)


@v1_router.post("/clients/{client_id}/revoke")
def clients_revoke(client_id: str, request: Request) -> dict:
    _require_owner(request)
    from .auth import clients as clients_mod
    try:
        return clients_mod.revoke_client(db, client_id)
    except KeyError:
        raise HTTPException(404, f"client {client_id} not found")


@v1_router.post("/clients/{client_id}/rotate")
def clients_rotate(client_id: str, request: Request) -> dict:
    _require_owner(request)
    from .auth import clients as clients_mod
    try:
        return clients_mod.rotate_client(db, client_id)
    except KeyError:
        raise HTTPException(404, f"client {client_id} not found")


def _lifespan_allows_real_library_write() -> bool:
    """Never let a TestClient / pytest process write the protected real library.

    Standalone uvicorn (the user's own server) may bootstrap the real root;
    test clients and pytest runs must have an explicit temporary AppContext
    (or a temporary root) instead.
    """
    import os as _os
    import sys as _sys
    if _os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    if "pytest" in _sys.modules:
        return False
    if "starlette.testclient" in _sys.modules or "fastapi.testclient" in _sys.modules:
        return False
    return True


@asynccontextmanager
async def _lifespan(application: FastAPI):
    """Start/stop the single AppContext when uvicorn runs the app directly.

    If an AppContext is already active (desktop entry point / test fixture),
    it is reused and NOT owned here: the creator keeps the write lease and
    closes it.  Standalone uvicorn bootstraps write mode, and on shutdown
    cancels batches, closes the database and releases the OS write lock.
    """
    ctx = core_bootstrap.current_context()
    owns = ctx is None or ctx.closed
    if owns:
        ctx = core_bootstrap.bootstrap(
            mode="write", command="uvicorn",
            allow_real_data=_lifespan_allows_real_library_write())
    application.state.context = ctx
    try:
        yield
    finally:
        if owns:
            try:
                ctx.task_manager.cancel_all()
                wait_all_batches(10)
            except Exception:
                pass
            ctx.close()


def create_app() -> FastAPI:
    _sync_from_current_context()
    try:
        from .logging_utils import install_log_redaction
        install_log_redaction()
    except Exception:
        pass
    application = FastAPI(title="LiteratureHub", version=PRODUCT_VERSION,
                          description="Local literature management API (v1)",
                          lifespan=_lifespan)
    application.add_middleware(ApiGuardMiddleware)
    api_errors.register_error_handlers(application)
    application.include_router(v1_router, prefix="/api/v1")
    application.include_router(v1_router, prefix="/api",
                               include_in_schema=False)
    application.add_api_route("/proxy.pac", proxy_pac, methods=["GET"],
                              include_in_schema=False)
    return application


app = create_app()
