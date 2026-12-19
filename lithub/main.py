"""FastAPI application: local literature management UI + REST API.

Run:  python -m uvicorn lithub.main:app --host 127.0.0.1 --port 8765
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import (FastAPI, HTTPException, Query, Request,
                     Response, UploadFile, File)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import importer as imp
from .config import Config, web_dir
from .db import Database
from .mdrender import render_markdown
from .connectors import proxy as proxy_mod   # 按需启停 + PAC(默认直连,名单走代理)
from .connectors.cdp_publishers._base import HumanActionRequested

cfg = Config.load()
db = Database(cfg.db_path())

app = FastAPI(title="LiteratureHub", version="1.1.0",
              description="Local literature management MVP (phase 01)")

WEB_DIR = web_dir()


@app.exception_handler(Exception)
async def on_error(request: Request, exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})


def _paper_or_404(paper_id: int) -> dict:
    row = db.paper_row(paper_id)
    if not row:
        raise HTTPException(404, f"paper {paper_id} not found")
    return row


def _resolve_file(paper_id: int, kind: str) -> tuple[Path, dict]:
    f = db.get_file(paper_id, kind)
    if not f:
        raise HTTPException(404, f"no {kind} file indexed for paper {paper_id}")
    # phase-7b: managed v2 (title-named disk mirror) → mapped → raw
    from . import managed_v2 as mv2
    candidates = []
    if kind == "pdf":
        try:
            p = mv2._managed_pdf_path(cfg, db, paper_id)
            if p:
                candidates.append(p)
        except Exception:
            pass
    elif kind == "md":
        try:
            p = mv2._managed_md_path(cfg, db, paper_id)
            if p:
                candidates.append(p)
        except Exception:
            pass
    candidates += [cfg.map_path(f["path"]), Path(f["path"])]
    for p in candidates:
        if p.is_file():
            return p, dict(f)
    raise HTTPException(
        410, f"no {kind} file available (tried title-named managed copy, "
             f"mapped and raw stored path)")


def _paper_detail(paper_id: int) -> dict:
    with db._lock:
        row = _paper_or_404(paper_id)
        row["authors"] = [r["name"] for r in db._conn.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (paper_id,))]
        row["tags"] = [r["name"] for r in db._conn.execute(
            "SELECT t.name FROM paper_tags pt JOIN tags t ON t.id=pt.tag_id "
            "WHERE pt.paper_id=? ORDER BY t.name", (paper_id,))]
        row["files"] = [dict(r) for r in db._conn.execute(
            "SELECT id, kind, rel_path, path, size, sha256, status, managed "
            "FROM files WHERE paper_id=? ORDER BY kind, rel_path", (paper_id,))]
        row["provenance"] = db.provenance(paper_id)
        if isinstance(row.get("keywords"), str):
            try:
                row["keywords"] = json.loads(row["keywords"])
            except json.JSONDecodeError:
                row["keywords"] = []
        return row

# ----------------------------- UI + assets -----------------------------

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    """The page, with THIS build's stamp injected.

    The frontend has no build step, so the only thing that can tell a tab it
    is stale is the backend. Injecting the stamp into the HTML makes the
    page's own build known SYNCHRONOUSLY (the old code fetched it async and a
    fast click sent "unknown" - 2026-09-20)."""
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    stamp = f'<script>window.__UI_BUILD="{_ui_build()}";</script>'
    if "window.__UI_BUILD" not in html:
        html = html.replace("</head>", "  " + stamp + "\n</head>", 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def _no_store_static(request, call_next):
    """Never let the browser cache the UI.

    A cached app.js is indistinguishable from "nothing changed" and cost two
    whole batches on 2026-09-20. It is a local single-user app: caching the
    page buys nothing and hides updates."""
    resp = await call_next(request)
    if request.url.path.startswith("/static/") or request.url.path == "/":
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


# ----------------------------- papers API ------------------------------

@app.get("/api/stats")
def stats() -> dict:
    return db.stats()


@app.get("/api/papers")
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
    rows = db.list_papers(query=query, year=year, has_pdf=has_pdf,
                          has_md=has_md, tag=tag, sort=sort, mode=mode,
                          kind=kind)
    if group_id is not None:
        ids = set(db.group_paper_ids(group_id))
        rows = [r for r in rows if r["id"] in ids]
    return rows


@app.get("/api/papers/{paper_id}")
def get_paper(paper_id: int) -> dict:
    return _paper_detail(paper_id)


EDITABLE = {"title", "year", "journal", "volume", "issue", "pages", "doi",
            "abstract", "keywords", "notes", "authors", "kind"}


@app.patch("/api/papers/{paper_id}")
def edit_paper(paper_id: int, body: dict[str, Any]) -> dict:
    _paper_or_404(paper_id)
    changed = {}
    for field, value in body.items():
        if field not in EDITABLE:
            continue
        if field == "year":
            value = int(value) if str(value).strip().isdigit() else None
        if field == "keywords":
            value = [k.strip() for k in str(value).split(",") if k.strip()] \
                if isinstance(value, str) else value
        if db.set_field(paper_id, field, value, "manual", 1.0):
            changed[field] = value
    db.reindex_fts(paper_id)
    return {"changed": changed}


@app.post("/api/papers/{paper_id}/tags")
def add_tag(paper_id: int, body: dict[str, str]) -> dict:
    _paper_or_404(paper_id)
    db.add_tag(paper_id, body.get("name", ""))
    return {"ok": True}


@app.delete("/api/papers/{paper_id}/tags")
def remove_tag(paper_id: int, name: str) -> dict:
    _paper_or_404(paper_id)
    db.remove_tag(paper_id, name)
    return {"ok": True}


def _delete_paper(paper_id: int, delete_managed: bool) -> dict:
    _paper_or_404(paper_id)
    purged = None
    if delete_managed:
        from . import managed_v2 as mv2
        purged = mv2.purge_managed(cfg, db, paper_id)  # guard: managed root only
    # audit BEFORE the delete: jobs.paper_id has an FK to papers
    db.create_job("remove_paper", paper_id, "done",
                  f"delete_managed={delete_managed}; "
                  f"purged={purged['files_removed'] if purged else 0}")
    with db.tx() as c:
        # explicit cleanup: paper_authors rows cascade via FK when the
        # pragma is on (Database.__init__), but external/maintenance
        # connections may run without it — orphan authors must never
        # survive a paper delete
        c.execute("DELETE FROM paper_authors WHERE paper_id=?", (paper_id,))
        c.execute("DELETE FROM papers WHERE id=?", (paper_id,))
    db._conn.execute("DELETE FROM papers_fts WHERE papers_id=?", (paper_id,))
    db._conn.execute("DELETE FROM papers_fts3 WHERE papers_id=?", (paper_id,))
    db._conn.commit()
    return {"ok": True, "delete_managed": delete_managed, "purged": purged,
            "note": "数据库记录已移除;原文献树永不被触碰"}


@app.delete("/api/papers/{paper_id}")
def delete_paper(paper_id: int,
                 delete_managed: bool = Query(False)) -> dict:
    """Remove the DB record; optionally also delete the paper's MANAGED
    attachment copies (data/library/ only - originals never touched)."""
    return _delete_paper(paper_id, delete_managed)


class BatchDeleteBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    delete_managed: bool = False


@app.post("/api/papers/delete-batch")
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

@app.get("/api/papers/{paper_id}/markdown")
def paper_markdown(paper_id: int) -> dict:
    p, _ = _resolve_file(paper_id, "md")
    html = render_markdown(p.read_text(encoding="utf-8", errors="replace"), paper_id)
    return {"paper_id": paper_id, "html": html}


@app.get("/api/papers/{paper_id}/pdf")
def paper_pdf(paper_id: int) -> FileResponse:
    p, _ = _resolve_file(paper_id, "pdf")
    # inline preview (phase-5 user feedback): never trigger a download
    return FileResponse(p, media_type="application/pdf",
                        filename="paper.pdf",
                        content_disposition_type="inline")


@app.get("/api/papers/{paper_id}/images/{name}")
def paper_image(paper_id: int, name: str) -> FileResponse:
    if "/" in name or "\\" in name or ".." in name or not name:
        raise HTTPException(400, "invalid image name")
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


@app.get("/api/papers/{paper_id}/export")
def export_paper(paper_id: int) -> dict:
    """metadata.json export (export format only - not the source of truth)."""
    return _paper_detail(paper_id)


# ----------------------------- workflows --------------------------------

@app.post("/api/import")
def run_import(body: dict[str, Any]) -> dict:
    root = body.get("root", "").strip()
    if not root:
        raise HTTPException(400, "root is required")
    r = Path(root)
    if not r.is_dir():
        raise HTTPException(400, f"not a directory: {root}")
    enrich = bool(body.get("enrich", cfg.get("import_defaults.enrich", True)))
    report = imp.import_root(
        r, db, enrich=enrich,
        crossref_mailto=cfg.get("connectors.crossref.mailto"),
        openalex_mailto=cfg.get("connectors.openalex.mailto"))
    # phase-6: classify kind + smart-title fixup for every newly created paper
    for p in report.papers:
        if not p.created:
            continue
        prow = db._conn.execute(
            "SELECT id FROM papers WHERE import_root=? AND folder=?",
            (str(r.resolve() if False else Path(root)), p.folder)).fetchone()
        if not prow:
            continue
        pid = int(prow["id"])
        row = db.paper_row(pid) or {}
        md_text = None
        fmd = db.get_file(pid, "md")
        if fmd:
            try:
                fp, _ = _resolve_file(pid, "md")
                md_text = fp.read_text(encoding="utf-8", errors="replace")
            except HTTPException:
                md_text = None
        stem = row["folder"].split("/")[-1]
        _classify_and_set(pid, stem, md_text)
        if clf.parse_bibtex_filename(stem) or clf.detect_truncation(stem):
            _smart_title_fixup(pid, stem)
    # (phase-7 auto-copy is handled inside importer._import_plan)
    # phase-7b: auto-copy at API layer (pure disk mirror, no DB rows)
    if cfg.get("app.manage_files", "copy") == "copy":
        from .managed_v2 import migrate_paper as _mp
        for p in report.papers:
            if p.created:
                try:
                    _prow = db._conn.execute(
                        "SELECT id FROM papers WHERE import_root=? AND folder=?",
                        (str(r), p.folder)).fetchone()
                    if _prow:
                        _mp(cfg, db, int(_prow["id"]))
                except Exception:
                    pass
    return json.loads(imp.report_json_path(report))


@app.post("/api/enrich/smart/{paper_id}")
def enrich_smart(paper_id: int) -> dict:
    """智能补齐（双路径）：
    A. Elsevier Scopus TITLE 搜索 —— 按标题精确查 Scopus 补缺字段
       （journal/doi/year/authors，source=elsevier 0.95）；
    B. 路径 A 后仍缺的字段 -> 读取该文献的 Markdown（受管库或原始路径）
       -> DeepSeek（connectors.ai，Anthropic 格式）识别元数据
       （source=ai 0.6，manual 永不被覆盖）。
    """
    import json as _json
    import re as _re
    row = _paper_or_404(paper_id)
    title = (row["title"] or "").strip()

    def _missing(r):
        miss = []
        for f in ("title", "year", "journal", "doi"):
            if not r[f]:
                miss.append(f)
        # JOIN, not bare paper_authors COUNT: orphan rows (author_id missing
        # from authors) must still count as "no authors" so smart enrich
        # re-runs the field instead of silently skipping it forever
        authors = db._conn.execute(
            "SELECT COUNT(*) n FROM paper_authors pa "
            "JOIN authors a ON a.id=pa.author_id WHERE pa.paper_id=?",
            (paper_id,)).fetchone()["n"]
        if not authors:
            miss.append("authors")
        return miss

    def _enrich_elsevier():
        out = {"hit": False, "filled": []}
        if not title or len(title) < 8:
            return out
        try:
            import requests as _req
            key_file = cfg.resolve_data_path(
                cfg.get("connectors.elsevier.api_key_file"))
            _key = open(key_file).read().strip()
            _r = _req.get(
                "https://api.elsevier.com/content/search/scopus",
                params={"query": f'TITLE("{title}")', "count": 3,
                        "view": "STANDARD"},
                headers={"X-ELS-APIKey": _key, "Accept": "application/json"},
                timeout=30)
            db.record_api_call("elsevier", paper_id, "smart-enrich")
            entries = (_r.json().get("search-results", {})).get("entry", [])
        except Exception:
            return out
        if not entries:
            return out
        hit = entries[0]
        t_hit = (hit.get("dc:title") or "").strip()
        if t_hit and title[:30].lower() not in t_hit.lower()                 and t_hit[:30].lower() not in title.lower():
            return out
        out["hit"] = True
        cand = {"doi": hit.get("prism:doi"),
                "journal": hit.get("prism:publicationName"),
                "year": (hit.get("prism:coverDate") or "")[:4] or None,
                "authors": (hit.get("dc:creator") or "").split("; ")
                           if hit.get("dc:creator") else []}
        for f, v in cand.items():
            if not v:
                continue
            if f == "authors":
                # JOIN: orphan paper_authors rows are NOT "having authors"
                have = db._conn.execute(
                    "SELECT COUNT(*) n FROM paper_authors pa "
                    "JOIN authors a ON a.id=pa.author_id WHERE pa.paper_id=?",
                    (paper_id,)).fetchone()["n"]
                if have:
                    continue
            elif row[f]:
                continue
            try:
                if db.set_field(paper_id, f, v, "elsevier", 0.95):
                    out["filled"].append(f)
            except Exception:
                pass
        return out

    def _read_md():
        from .managed_v2 import _managed_md_path
        try:
            mp = _managed_md_path(cfg, db, paper_id)
            if mp and mp.is_file():
                return mp.read_text(encoding="utf-8", errors="replace")
        except Exception:
            pass
        mrow = db._conn.execute(
            "SELECT path FROM files WHERE paper_id=? AND kind='md'",
            (paper_id,)).fetchone()
        if mrow and mrow[0]:
            for cand in (Path(mrow[0]), cfg.map_path(mrow[0])):
                try:
                    if cand.is_file():
                        return cand.read_text(encoding="utf-8",
                                              errors="replace")
                except OSError:
                    continue
        return ""

    def _enrich_deepseek(md_text):
        out = {"filled": []}
        from .connectors.ai import AiProvider
        try:
            prov = AiProvider(
                cfg.get("connectors.ai.base_url"),
                cfg.resolve_data_path(cfg.get("connectors.ai.api_key_file")),
                cfg.get("connectors.ai.model", "deepseek-v4-flash"),
                provider=cfg.get("connectors.ai.provider", "deepseek"))
        except Exception as e:
            out["error"] = f"ai not configured: {e}"
            return out
        sys_prompt = ("You extract bibliographic metadata from an academic "
                      "document. Reply with ONLY a JSON object, no thinking, "
                      "no code fences, no explanation. Keys: title, authors "
                      "(array), year, journal, volume, issue, pages, doi, "
                      "keywords (array). Use null for unknown fields. Do not "
                      "invent values.")
        try:
            raw = prov.chat(sys_prompt,
                            "Document head: " + md_text[:8000],
                            max_tokens=2048)
            db.record_api_call("ai", paper_id, "smart-enrich")
        except Exception as e:
            out["error"] = f"ai call failed: {str(e)[:150]}"
            return out
        data = None
        try:
            data = _json.loads(raw)
        except Exception:
            m = _re.search(r"\{[^}]*\}", raw, _re.S)
            if m:
                try:
                    data = _json.loads(m.group(0))
                except Exception:
                    data = None
        if not isinstance(data, dict):
            out["error"] = f"ai returned non-JSON: {raw[:100]}"
            return out
        for f, v in data.items():
            if f not in ("title", "year", "journal", "volume", "issue",
                         "pages", "doi", "authors", "keywords"):
                continue
            if v in (None, "", [], "null"):
                continue
            if f == "authors":
                if isinstance(v, str):
                    v = [a.strip() for a in v.split(",") if a.strip()]
                # JOIN: orphan paper_authors rows are NOT "having authors"
                have = db._conn.execute(
                    "SELECT COUNT(*) n FROM paper_authors pa "
                    "JOIN authors a ON a.id=pa.author_id WHERE pa.paper_id=?",
                    (paper_id,)).fetchone()["n"]
                if have:
                    continue
            elif f in ("title", "year", "journal", "doi") and row[f]:
                continue
            try:
                if db.set_field(paper_id, f, v, "ai", 0.6):
                    out["filled"].append(f)
            except Exception:
                pass
        return out

    a = _enrich_elsevier()
    missing = _missing(_paper_or_404(paper_id))
    b = {}
    if missing:
        md_text = _read_md()
        if md_text:
            b = _enrich_deepseek(md_text)
        else:
            b = {"error": "no markdown available for this paper"}
    return {"paper_id": paper_id, "elsevier": a, "deepseek": b,
            "remaining": _missing(_paper_or_404(paper_id))}


@app.post("/api/enrich/{paper_id:int}")
def enrich_paper(paper_id: int) -> dict:
    _paper_or_404(paper_id)
    result = imp.enrich_from_remotes(
        db, paper_id,
        crossref_mailto=cfg.get("connectors.crossref.mailto"),
        openalex_mailto=cfg.get("connectors.openalex.mailto"))
    db.reindex_fts(paper_id)
    return result


class ExternalSearchRequest(BaseModel):
    """Search request - the frontend sends numeric start/count, so the schema
    must accept ints (a dict[str, str] body turned exactly that into HTTP 422)."""
    query: str = Field(min_length=1, max_length=400)
    start: int = Field(default=0, ge=0, le=10000)
    count: int = Field(default=10, ge=1, le=100)


@app.post("/api/search/external")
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


@app.post("/api/search-group/{group_id}/move")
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


@app.post("/api/import/elsevier")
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

    def _attach(pid: int) -> None:
        if group_id:
            db.group_add_papers(int(group_id), [pid])

    for e in entries:
        doi = (e.get("doi") or "").strip()
        title = (e.get("title") or "").strip()
        if not title:
            result["errors"].append({"title": title, "detail": "entry has no title"})
            continue
        if doi:
            dup = db._conn.execute(
                "SELECT id FROM papers WHERE doi_normalized=?", (doi.lower(),)).fetchone()
            if dup:
                _attach(int(dup["id"]))    # already in library: still join the group
                result["skipped"].append({"title": title, "doi": doi,
                                          "detail": "doi already in library"})
                continue
        paper_id, created = db.upsert_paper(
            f"scopus/{doi or title[:60]}", import_root="elsevier-api")
        if not created:
            _attach(paper_id)
            result["skipped"].append({"title": title, "doi": doi,
                                      "detail": "already imported"})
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
        if fetch_abstract and doi:
            try:
                abstract = elsevier.article_abstract(doi, key_file)
                if abstract:
                    db.set_field(paper_id, "abstract", abstract.strip(), "elsevier", 0.9)
            except Exception as ex:
                result["errors"].append({"title": title,
                                         "detail": f"abstract fetch: {ex}"})
        db.reindex_fts(paper_id)
        db.set_status(paper_id)
        _attach(paper_id)
        result["imported"].append({"paper_id": paper_id, "title": title, "doi": doi})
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


@app.post("/api/download/{paper_id}")
def download_pdf(paper_id: int) -> dict:
    """OA-first, then dedicated-Chrome CDP. Honest statuses, never fake success.
    Phase-8: downloaded pdfs land title-named at data/library/{title}.pdf."""
    from . import managed_v2 as mv2
    from .connectors import cdp as cdp_mod
    row = _paper_or_404(paper_id)
    if row["pdf_status"] == "available":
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


# in-memory batch progress (paper_id -> status per batch)
_batch_progress: dict[int, dict] = {}
_batch_threads: list = []


def wait_all_batches(timeout: float = 30.0) -> None:
    """Join all background batch threads (tests call this before closing
    the shared sqlite connection - a live worker on a closed connection
    crashes the interpreter with an access violation)."""
    import time as _t
    deadline = _t.time() + timeout
    for th in list(_batch_threads):
        remain = max(0.05, deadline - _t.time())
        th.join(remain)
    # acquire-framework batches keep their own thread list (lithub/acquire/runner.py)
    from .acquire import runner as _acquire_runner
    _acquire_runner.wait_all(max(0.05, deadline - _t.time()))


@app.post("/api/convert/batch")          # static path BEFORE the param route
def convert_batch(body: ConvertBatchBody) -> dict:
    """Server-side batch PDF->MD conversion (serial, concurrency 1) in a
    BACKGROUND thread - returns the batch_id immediately so the frontend can
    poll /api/batch-progress/{id} while conversion runs (a synchronous loop
    here made the progress modal stick at 0/N)."""
    batch_id = db.create_job("batch_convert", None, "running",
                             f"total={len(body.paper_ids)} done=0")
    _batch_progress[batch_id] = {
        "total": len(body.paper_ids), "done": 0, "current": None,
        "items": {pid: "queued" for pid in body.paper_ids},
        "state": "running", "results": []}

    import threading
    def _run():
        done = 0
        for pid in body.paper_ids:
            _batch_progress[batch_id]["current"] = pid
            _batch_progress[batch_id]["items"][pid] = "converting"
            try:
                r = _convert_one(pid)
                _batch_progress[batch_id]["results"].append(
                    {"paper_id": pid, **r})
                _batch_progress[batch_id]["items"][pid] = r.get("status", "done")
                if r.get("status") != "error":
                    done += 1
            except HTTPException as e:
                _batch_progress[batch_id]["results"].append(
                    {"paper_id": pid, "status": "error",
                     "detail": str(e.detail)[:150]})
                _batch_progress[batch_id]["items"][pid] = "error"
            _batch_progress[batch_id]["done"] = done
            with db.tx() as c:
                c.execute("UPDATE jobs SET detail=? WHERE id=?",
                          (f"total={len(body.paper_ids)} done={done}", batch_id))
        _batch_progress[batch_id]["current"] = None
        _batch_progress[batch_id]["state"] = "done"
        with db.tx() as c:
            c.execute("UPDATE jobs SET status='done' WHERE id=?", (batch_id,))

    th = threading.Thread(target=_run, daemon=True)
    _batch_threads.append(th)
    th.start()
    return {"batch_id": batch_id, "results": []}


@app.get("/api/batch-progress/{batch_id}")
def batch_progress(batch_id: int) -> dict:
    """Poll batch conversion/acquisition progress (frontend calls every 2s).
    In-memory entries carry their own state once the worker finishes."""
    p = _batch_progress.get(batch_id)
    if p is None:
        # acquire-framework batches keep their own state (lithub/acquire/runner.py)
        from .acquire import runner as _acquire_runner
        p = _acquire_runner.progress(batch_id)
    if not p:
        row = db._conn.execute(
            "SELECT status, detail FROM jobs WHERE id=?",
            (batch_id,)).fetchone()
        if row and row["status"] == "done":
            return {"batch_id": batch_id, "state": "done", **_parse_progress(row["detail"])}
        raise HTTPException(404, f"batch {batch_id} not found")
    return {"batch_id": batch_id, "state": p.get("state", "running"), **p}


def _parse_progress(detail: str) -> dict:
    import re as _re
    m = _re.search(r"total=(\d+) done=(\d+)", detail or "")
    return {"total": int(m.group(1)) if m else 0,
            "done": int(m.group(2)) if m else 0}


@app.post("/api/convert/{paper_id:int}")
def convert_to_md(paper_id: int) -> dict:
    return _convert_one(paper_id)


def _convert_one(paper_id: int) -> dict:
    """MinerU PDF->MD conversion - full loop: submit, poll, download, EXTRACT,
    land {title}.md + images in data/mineru (title-named, phase-8 rule),
    update files table and FTS. The zip is an intermediate product - never
    indexed into the library."""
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
        zip_path = client.wait_and_download(p, scratch, title=row["title"])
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
    """Extract the MinerU zip and land artifacts title-named (phase-8 §1.1)."""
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
        landed = mv2.land_mineru_artifacts(cfg, db, paper_id, src_md, images)
    # index into files table: md row + image rows (rel_path keeps the
    # images/{name} contract used by /api/papers/{id}/images/{name}).
    # Long UNC paths: glob() returns plain-form paths that Windows cannot
    # open past MAX_PATH — re-wrap ONLY genuinely long ones with \\?\
    from . import managed_v2 as _mv2

    def _lp(p: Path) -> Path:
        s = str(p)
        return Path(_mv2._to_long_path(s)) if len(s) > 250 else p

    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    md_path = _lp(Path(str(landed["md_path"])))
    db.upsert_file(paper_id, "md", md_path, Path(landed["md_path"]).name,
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


@app.get("/api/jobs")
def jobs(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return db.list_jobs(limit)


@app.get("/api/usage")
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
    row = db.paper_row(paper_id) or {}
    kind, conf, evidence = clf.classify_paper(
        filename_stem, md_text, row.get("journal"),
        has_title=bool(row.get("title")), has_doi=bool(row.get("doi")))
    db.set_field(paper_id, "kind", kind, "heuristic", conf)
    db.create_job("classify", paper_id, "done",
                  f"kind={kind} conf={conf} evidence={';'.join(evidence)}")


def _smart_title_fixup(paper_id: int, stem: str) -> None:
    """BibTeX-style filename or truncation: never keep the author/garbage as
    title; try fuzzy completion via Crossref/OpenAlex with threshold."""
    from .connectors import crossref as cr, openalex as oa

    row = db.paper_row(paper_id) or {}
    bib = clf.parse_bibtex_filename(stem)
    truncated = clf.detect_truncation(stem)
    if bib:
        # author/year/journal/volume/article recorded; title CLEARED
        db.set_field(paper_id, "title", "", "filename", 0.0) if False else None
        with db.tx() as c:
            c.execute("UPDATE papers SET title=NULL WHERE id=?", (paper_id,))
            c.execute("DELETE FROM metadata_provenance WHERE paper_id=? AND "
                      "field='title'", (paper_id,))
        db.set_field(paper_id, "year", bib["year"], "filename", 0.6)
        db.set_field(paper_id, "journal", bib["journal"], "filename", 0.6)
        db.set_field(paper_id, "volume", bib["volume"], "filename", 0.6)
        db.set_field(paper_id, "authors", [bib["author"]], "filename", 0.6)
        db.create_job("bibtex_name", paper_id, "done",
                      f"author={bib['author']} year={bib['year']} "
                      f"journal={bib['journal']} vol={bib['volume']} "
                      f"article={bib['article']} (title withheld)")
        fragment, extra = "", {"author": bib["author"].strip(),
                               "year": bib["year"],
                               "journal": bib["journal"]}
    elif truncated:
        db.set_field(paper_id, "title", stem, "filename", 0.25)
        db.create_job("title_truncated", paper_id, "done",
                      f"stem_len={len(stem)}")
        fragment, extra = stem[:80], {}
    else:
        return
    title, meta = clf.fuzzy_complete_title(db, _NS(cr, oa), fragment, extra)
    if title:
        db.set_field(paper_id, "title", title, meta["source"],
                     meta["confidence"])
        db.create_job("fuzzy_title", paper_id, "done",
                      f"via={meta['source']} conf={meta['confidence']}")
    else:
        db.create_job("fuzzy_title", paper_id, "no_match",
                      "no candidate above threshold")


def _NS(cr, oa):
    class _C:
        pass
    c = _C(); c.crossref = cr; c.openalex = oa
    return c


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


@app.get("/api/review/queue")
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


@app.post("/api/review/{paper_id:int}")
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


@app.get("/api/duplicates")
def duplicates() -> dict:
    return db.duplicate_report()


# ----------------------- phase-2: duplicate handling ------------------------

@app.get("/api/duplicates/papers")
def duplicates_papers(min_score: float = Query(0.65, ge=0.0, le=1.0),
                      limit: int = Query(200, ge=1, le=2000)) -> dict:
    """Suspected same-work paper pairs (title similarity) for human merge.
    same_doi pairs carry a keep-suggestion (phase-4 semi-auto)."""
    pairs = db.suspected_pairs(min_score)
    for p in pairs:
        p["suggestion"] = db.keep_suggestion(p["a"], p["b"]) \
            if p["same_doi"] else None
    return {"count": len(pairs), "items": pairs[:limit]}


@app.post("/api/duplicates/auto-merge")
def duplicates_auto_merge() -> dict:
    """One click: merge every same_doi suspected pair following the
    keep-suggestion (existing /api/merge semantics: db-only, audited,
    manual-protected, undoable)."""
    pairs = db.suspected_pairs(0.65)
    done, skipped, errors = [], [], []
    for p in pairs:
        if not p["same_doi"]:
            continue
        sug = db.keep_suggestion(p["a"], p["b"])
        keep, drop = (p["a"], p["b"]) if sug["keep"] == "a" else (p["b"], p["a"])
        try:
            r = db.merge_papers(keep["id"], drop["id"])
            done.append({"kept": r["kept"], "dropped": r["dropped"],
                         "merge_log_id": r["merge_log_id"]})
        except Exception as e:
            errors.append({"pair": f"{p['a']['folder']} <-> {p['b']['folder']}",
                           "detail": str(e)[:200]})
    return {"merged": len(done), "skipped_non_doi": sum(
                1 for p in pairs if not p["same_doi"]),
            "results": done, "errors": errors}


@app.post("/api/duplicates/files/auto-mark")
def duplicates_files_auto_mark() -> dict:
    """Same-sha groups: keep one canonical file indexed, mark the rest
    'duplicate' (pure bookkeeping; nothing on disk changes)."""
    return db.auto_mark_duplicate_files()


@app.post("/api/duplicates/files/rollback")
def duplicates_files_rollback() -> dict:
    """Restore ALL 'duplicate' file marks to 'indexed' (undo auto-mark)."""
    return db.rollback_duplicate_marks()


@app.get("/api/duplicates/versions")
def duplicates_versions() -> dict:
    """Papers holding multiple DIFFERENT pdf versions + primary suggestion."""
    items = db.version_conflicts()
    return {"count": len(items), "items": items}


@app.get("/api/merges")
def merges(limit: int = Query(50, ge=1, le=500)) -> list[dict]:
    return db.list_merges(limit)


@app.post("/api/merge/undo/{merge_log_id}")
def merge_undo(merge_log_id: int) -> dict:
    try:
        return db.undo_merge(merge_log_id)
    except KeyError:
        raise HTTPException(404, f"merge_log {merge_log_id} not found")
    except ValueError as e:
        raise HTTPException(409, str(e))


class BatchReviewBody(BaseModel):
    mode: str = Field(pattern="^(papers|source)$")
    paper_ids: list[int] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    max_conf: float = Field(0.75, ge=0.0, le=1.0)


@app.post("/api/review/batch")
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

@app.post("/api/reclassify")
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
    paper_ids: list[int] = Field(min_length=1, max_length=50)
    convert: bool = False   # MinerU conversion per success is opt-in in batch
    #: which acquisition chain to run (GET /api/acquire/chains). Absent = the
    #: legacy OA-then-CDP loop below, unchanged.
    chain: str | None = None
    #: the asking page's UI build, only read for chains that run their own
    #: batch (the CDP chain refuses a page that cannot show its panel)
    ui: str | None = None


# ------------- 设置:项目里全部开关,由用户在页面上决定 -------------
# 纪律(用户 2026-12-07):启用 / 禁用不替用户决定。每个开关在 lithub/settings.py
# (或链路的 SWITCHES)里登记一次,页面的「设置」窗口照它生成控件。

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


@app.get("/api/settings")
def settings_get() -> dict:
    """页面「设置」窗口的内容:全部开关(按分组),各带当前值、默认值与默认值的来历。"""
    from . import settings as settings_mod
    return settings_mod.snapshot(cfg)


@app.post("/api/settings")
def settings_apply(body: SettingsBody) -> dict:
    """「应用 / 保存」:把改动写进 config/config.local.json(先留一份备份)并立即生效,
    不用重启服务。先整体校验——有一项不合法就一项都不写,原因在 rejected 里逐项给出
    {键: 原因}(所以校验失败也回 200:这不是传输错误,窗口要把原因标在对应控件旁边)。
    响应的其余部分与 GET 相同;其中的 errors 始终只是「开关没加载出来」的列表。"""
    from . import settings as settings_mod
    try:
        r = settings_mod.apply(cfg, body.values)
    except ValueError as e:              # 配置文件本身不是合法 JSON 等
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"写入配置失败:{type(e).__name__}: {e}")
    if r["ok"]:
        _settings_note("已应用", r["ok"], body.values)
    return {**settings_mod.snapshot(cfg), "applied": r["ok"], "rejected": r["errors"]}


@app.post("/api/settings/reset")
def settings_reset(body: SettingsResetBody) -> dict:
    """「恢复默认」:把这些键从本地配置里删掉,回到登记时声明的默认行为。"""
    from . import settings as settings_mod
    try:
        r = settings_mod.reset(cfg, body.keys)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except OSError as e:
        raise HTTPException(500, f"写入配置失败:{type(e).__name__}: {e}")
    if r["ok"]:
        _settings_note("已恢复默认", r["ok"], {})
    return {**settings_mod.snapshot(cfg), "applied": r["ok"], "rejected": r["errors"]}


@app.get("/api/acquire/chains")   # static path BEFORE /api/acquire/{paper_id}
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
    return {"chains": [acquire.describe(c, cfg) for c in chains],
            "default_chain": cfg.get("acquire.default_chain") or "multisource",
            "fallback": bool(cfg.get("acquire.fallback", True)),
            "extensions_dir": str(acquire.registry.extensions_dir(cfg)),
            "errors": errors}


@app.post("/api/acquire/batch")   # static path BEFORE /api/acquire/{paper_id}
def acquire_batch(body: AcquireBatchBody) -> dict:
    """Batch acquisition in a background thread. Progress: GET
    /api/batch-progress/{batch_id} (same poll endpoint as batch MD
    conversion).

    With `chain` (the page's chain selector): run that one chain through the
    acquire framework (lithub/acquire) - every file passes the same
    completeness / is-this-the-paper gate before it is landed. Without it:
    the legacy OA-then-CDP loop, unchanged."""
    if body.chain:
        return _start_chain_batch(body)
    batch_id = db.create_job("batch_acquire", None, "running",
                             f"total={len(body.paper_ids)} done=0")
    _batch_progress[batch_id] = {
        "total": len(body.paper_ids), "done": 0, "current": None,
        "items": {pid: "queued" for pid in body.paper_ids}}
    import threading
    threading.Thread(
        target=_acquire_batch_run,
        args=(batch_id, list(body.paper_ids), body.convert),
        daemon=True).start()
    return {"batch_id": batch_id, "total": len(body.paper_ids),
            "progress": f"/api/batch-progress/{batch_id}"}


@app.post("/api/acquire/batch/{batch_id}/cancel")
def acquire_batch_cancel(batch_id: int) -> dict:
    """Stop a chain-framework batch: the paper being fetched is finished, the
    rest are marked `cancelled`. (CDP batches have their own 「结束整批」
    button in the task panel and are not stopped here.)"""
    from .acquire import runner as _acquire_runner
    if not _acquire_runner.cancel(batch_id):
        raise HTTPException(404, f"batch {batch_id} is not running")
    return {"batch_id": batch_id, "state": "cancelling"}


def _acquire_batch_run(batch_id: int, paper_ids: list[int], convert: bool) -> None:
    done = 0
    for pid in paper_ids:
        _batch_progress[batch_id]["current"] = pid
        _batch_progress[batch_id]["items"][pid] = "acquiring"
        try:
            row = db.paper_row(pid)
            if not row:
                st = "not_found"
            elif row["pdf_status"] == "available":
                st = "already_available"
            elif not row.get("doi"):
                st = "no_doi"
            else:
                r = _try_acquire(pid, row["doi"], row)
                st = r.get("status", "error")
                if st == "downloaded" and convert and \
                        db.paper_row(pid)["md_status"] != "available":
                    try:
                        _convert_one(pid)
                    except HTTPException:
                        pass
            if st not in ("error", "not_found", "no_doi"):
                done += 1
        except HTTPException as e:
            st = f"error: {str(e.detail)[:80]}"
        except Exception as e:
            st = f"error: {str(e)[:80]}"
        _batch_progress[batch_id]["items"][pid] = st
        _batch_progress[batch_id]["done"] = done
        db._conn.execute(
            "UPDATE jobs SET detail=? WHERE id=?",
            (f"total={len(paper_ids)} done={done}", batch_id))
        db._conn.commit()
    _batch_progress[batch_id]["current"] = None
    _batch_progress[batch_id]["state"] = "done"
    db._conn.execute("UPDATE jobs SET status='done' WHERE id=?", (batch_id,))
    db._conn.commit()


def _start_chain_batch(body: AcquireBatchBody) -> dict:
    """POST /api/acquire/batch with a `chain`: run ONE named acquisition
    chain (lithub/acquire). The page sequences chains itself and calls this
    once per chain with the papers still missing a pdf."""
    from . import acquire
    from .connectors.base import NotConfigured
    chain = acquire.get(body.chain, cfg)
    if chain is None:
        raise HTTPException(404, (
            f"没有名为 '{body.chain}' 的获取链路;"
            "GET /api/acquire/chains 列出全部已注册的链路"))
    try:
        if chain.EXECUTION == acquire.CHAIN:
            return chain.run_batch(body.paper_ids, body.ui)
        return acquire.runner.start(
            chain, body.paper_ids, cfg=cfg, db=db, skip_group=SKIP_GROUP,
            convert_hook=_convert_one if body.convert else None,
            log=lambda text: _append_batch_log(cfg, text))
    except NotConfigured as e:
        job_id = db.create_job("batch_acquire", None, "not_configured",
                               f"chain={chain.NAME}: {e}"[:300])
        raise HTTPException(501, f"{e} (job #{job_id})")


@app.post("/api/acquire/{paper_id}")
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
    if row["pdf_status"] == "available":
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
    # 500 = same ceiling as delete-batch; a publisher group can exceed the old
    # 100 and the UI sends the whole selection at once (2026-11-09: 249 papers
    # from the "插件可下-待下载" group were rejected with 422).
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    #: the asking page's own UI build (from /api/version). Required: the
    #: frontend has no build step, so a tab left open across a code change
    #: keeps running the OLD js and would silently show none of the new
    #: panel. On 2026-09-20 exactly that happened twice and looked like "you
    #: changed nothing" - hence a hard refusal instead of a silent mismatch.
    ui: str | None = None


_CDP_KINDS = ("article", "conference", "thesis")
# batch_id -> runtime state (thread, events, per-item status)
_cdp_batches: dict[int, dict] = {}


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


def _start_cdp_batch(paper_ids: list[int], ui: str | None) -> dict:
    """Start ONE CDP batch: eligibility, single-flight, background worker.

    The whole body of POST /api/cdp/batch lives here so that the "cdp"
    acquisition chain (lithub/acquire/chains/cdp.py) can start exactly the same
    batch - the page's chain selector sequences chains, and a CDP batch must
    keep every rule below whichever button started it.

    Eligibility: kind in {article, conference, thesis} AND no pdf yet
    (PPT/other kinds are never auto-downloaded). Runs in a background
    thread; the FIRST visit to each publisher domain PAUSES until the
    frontend confirms the human finished (or ruled out) the captcha —
    even when no captcha is visible (phase-8 §4.2 hard requirement).

    SINGLE-FLIGHT: two batches at once would spawn two Chrome instances on
    the SAME debug port; the second downloader then attaches to the first
    batch's browser and the workers fight over one tab — pdfs land in the
    WRONG paper's folder (observed live 2026-09-15). Starting a new batch
    therefore cancels any running one first and waits for it to die."""
    import threading
    import time as _t

    if ui != _ui_build():
        raise HTTPException(409, (
            "本页面的前端是旧版(或不是本服务发出的页面),新版任务面板无法显示。"
            "请按 Ctrl+F5 刷新页面后重试。"
            f"(页面版本 {ui or '未知'} / 后端版本 {_ui_build()})"))

    # 没有一篇够格的请求不该惊动任何东西:不取消正在跑的批次、不建任务、更不拉起
    # Chrome。以前空批次也会先 downloader.start() 再遍历空列表——窗口白弹一下、
    # 登录资料目录被白写一遍(2026-12-07 实测)。页面的链路编排让「回退到 CDP 但
    # 剩下的都不够格」很常见,所以必须赶在单飞逻辑之前就停下。
    eligible, rejected = _cdp_eligible(paper_ids)
    if not eligible:
        return _cdp_nothing_to_do(rejected)

    for st in _cdp_batches.values():
        if st.get("state") == "running":
            st["cancelled"] = True
            st["event"].set()
    deadline = _t.time() + 30
    while _t.time() < deadline:
        if not any(s.get("state") == "running"
                   for s in _cdp_batches.values()):
            break
        _t.sleep(0.5)
    else:
        raise HTTPException(
            409, "上一个 CDP 批次仍在收尾(下载中的文件不中断),请稍候几秒重试;"
                 "或点击右上角「关闭后台服务」后重新启动")

    # 等旧批次收尾的那几秒里它可能刚好落地了 PDF:开跑前再算一遍
    eligible, rejected = _cdp_eligible(paper_ids)
    if not eligible:
        return _cdp_nothing_to_do(rejected)

    batch_id = db.create_job("batch_cdp", None, "running",
                             f"total={len(eligible)} done=0")
    _cdp_batches[batch_id] = _new_cdp_state(eligible)
    threading.Thread(target=_cdp_batch_run, args=(batch_id, eligible),
                     daemon=True).start()
    return {"batch_id": batch_id, "eligible": eligible, "rejected": rejected,
            "progress": f"/api/cdp/batch/{batch_id}/progress"}


def _cdp_nothing_to_do(rejected: list[dict]) -> dict:
    """Answer of a CDP batch request in which no paper is eligible: nothing was
    started, so there is no batch_id and no progress to poll."""
    return {"batch_id": None, "eligible": [], "rejected": rejected,
            "progress": None}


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
        elif row["pdf_status"] == "available":
            rejected.append({"paper_id": pid, "reason": "pdf already available"})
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


@app.post("/api/cdp/batch")
def cdp_batch(body: CdpBatchBody) -> dict:
    """Batch PDF download via visible CDP-controlled Chrome (the human-verification
    panel lives with the batch). The rules are in _start_cdp_batch."""
    return _start_cdp_batch(body.paper_ids, body.ui)


def _ui_build() -> str:
    """Stamp of the static frontend (no build step: app.js IS the frontend).

    A tab keeps the JS it loaded, so after any change to web/ the open page is
    silently old. On 2026-09-20 that turned the new confirmation panel into a
    page that showed nothing while the batch waited: the user saw "1/87" stuck
    and shut the service down. The progress payload therefore carries ui_stale
    and a stale page may not be waited on."""
    try:
        st = (WEB_DIR / "app.js").stat()
        return f"{int(st.st_mtime)}-{st.st_size}"
    except OSError:
        return "unknown"


def _abort_stale_ui(batch_id: int, paper_id: int | None) -> None:
    """Stop the batch instead of waiting for a panel nobody can see."""
    st = _cdp_batches[batch_id]
    msg = ("前端页面已过期(旧版 JS),无法弹出确认面板:本批次已中止。"
           "请按 Ctrl+F5 刷新页面后重跑。")
    st["state"] = "error"
    st["detail"] = msg
    if paper_id is not None:
        st["items"][paper_id] = "error: 前端页面过期"
    st["cancelled"] = True
    st["event"].set()
    st["panel_event"].set()
    try:
        db._conn.execute("UPDATE jobs SET status='error', detail=? WHERE id=?",
                         (msg, batch_id))
        db._conn.commit()
    except Exception:
        pass
    _append_batch_log(cfg, f"batch #{batch_id} ABORTED: {msg}")


def _new_cdp_state(paper_ids: list[int]) -> dict:
    """The batch state dict. One factory so tests and the worker cannot
    drift apart on which keys exist (a hand-built state missing one blew up
    the gate the first time the panel was added)."""
    import threading
    return {
        "total": len(paper_ids), "done": 0, "current": None,
        "items": {pid: "queued" for pid in paper_ids},
        "confirmed_domains": set(),
        "pending_domain": None, "pending_key": None,
        "unsupported_seen": {},
        "event": threading.Event(), "cancelled": False, "state": "running",
        # phase-9: the human decision panel
        "panel_event": threading.Event(), "pending": None,
        "skipped_paper": None, "skipped": [],
        "results": [],
    }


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


def _open_panel(batch_id: int, paper_id: int | None, *, kind: str, stage: str,
                page: dict | None = None, publisher: str = "",
                actions: tuple[str, ...] = ("skip_paper", "cancel"),
                attempts: int = 1, waiting: bool = False) -> None:
    """Publish/refresh the "current paper" card the batch panel renders.

    The panel itself lives for the WHOLE batch (user, 2026-09-20), so this
    only ever replaces the current-paper section. That is what makes a silent
    failure impossible: after the human clicks "我已过掉人机验证" the panel
    keeps showing the live status with 跳过本篇 still clickable, so a paywall
    discovered a minute later is one click away instead of an invisible dead
    end.

    `waiting=True` marks the paper as blocked on a human answer (and logs it);
    a routine refresh leaves the item status alone."""
    st = _cdp_batches[batch_id]
    page = page or {}          # callers may refresh without a page probe
    pend = st.get("pending")
    if pend and pend.get("paper_id") == paper_id:
        # same paper: refresh in place, never replace (keeps the human's
        # context - title/page/remember box - and the panel stays mounted)
        pend.update({
            "kind": kind, "stage": stage, "attempts": attempts,
            "actions": list(actions), "publisher": publisher or pend["publisher"],
            "host": _host_of(page) or pend.get("host", ""),
            # a refresh without a page probe must not erase what the panel
            # already knows about the page
            "page": ({k: page.get(k) or "" for k in ("url", "title", "error")}
                     if page else pend.get("page") or {}),
            "known_skip": (db.paper_skip(paper_id) or {}),
        })
        if waiting and paper_id:
            st["items"][paper_id] = "human_verify"
        return
    row = db.paper_row(paper_id) if paper_id else None
    st["pending"] = {
        "kind": kind, "paper_id": paper_id,
        "doi": (row or {}).get("doi") or "",
        "title": (row or {}).get("title") or "",
        "publisher": publisher, "host": _host_of(page),
        "stage": stage, "attempts": attempts, "actions": list(actions),
        "page": {k: page.get(k) or "" for k in ("url", "title", "error")},
        # a memory already on record for THIS paper: the panel shows it and
        # offers an undo (a wrongly ticked 记住 would otherwise hide it for
        # good)
        "known_skip": (db.paper_skip(paper_id) or {}),
        "opened_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "decision": None, "request": None, "remember": False,
    }
    if waiting and paper_id:
        st["items"][paper_id] = "human_verify"
        st["panel_event"].clear()
        # a silent panel wait is indistinguishable from a hang in the log (the
        # 2026-09-20 batch looked hung for exactly that reason)
        _append_batch_log(
            cfg, f"batch #{batch_id} paper {paper_id} needs a human decision "
                 f"({kind}, stage={stage}, publisher={publisher or '-'}, "
                 f"attempt {attempts}) - waiting up to "
                 f"{_HUMAN_WAIT_S / 60:.0f} min")
    st["event"].set()          # also wakes the domain-gate loop


def _close_panel(batch_id: int) -> dict:
    """Drop the panel - only when its paper reached a final state."""
    st = _cdp_batches[batch_id]
    pend = st.get("pending") or {}
    st["pending"] = None
    return pend


class _SkipRequested(HumanActionRequested):
    """Raised from the progress callback to unwind a running flow."""

    def __init__(self, action: str):
        super().__init__(action)
        self.action = action


class _RetryRequested(HumanActionRequested):
    """The human dealt with the wall (login / captcha / purchase) and wants
    THIS paper attempted again - the panel's 重试本篇."""


def _consume_request(batch_id: int, paper_id: int | None) -> str | None:
    """Read AND clear the human's request for this paper.

    A request is a one-shot: once the worker acts on it, the button must not
    fire again on the next stage checkpoint."""
    pend = _cdp_batches[batch_id].get("pending") or {}
    if paper_id is not None and pend.get("paper_id") != paper_id:
        return None
    req = pend.get("request")
    if req:
        pend["request"] = None
    return req


def _await_decision(batch_id: int, timeout_s: float | None = None) -> tuple[str, dict]:
    """Block until the human decides; ('timeout', pend) when nobody answers.

    `timeout_s=None` reads the module constant at CALL time so a test (or a
    future setting) can shorten the wait without redefining the function.
    The consumed decision is cleared, so the same panel can be waited on
    again later for the same paper (gate first, then an access wall)."""
    import time as _t
    if timeout_s is None:
        timeout_s = _HUMAN_WAIT_S
    st = _cdp_batches[batch_id]
    deadline = _t.time() + timeout_s
    while _t.time() < deadline:
        if st["cancelled"]:
            return "cancel", st.get("pending") or {}
        if st.get("ui_stale"):
            # a poll revealed the page cannot render panels at all: stop
            # waiting instead of burning the whole window (2026-09-20)
            return "stale_ui", st.get("pending") or {}
        pend = st.get("pending") or {}
        if pend.get("decision"):
            action = pend["decision"]
            pend["decision"] = None
            pend["request"] = None
            return action, pend
        st["panel_event"].wait(timeout=2)
    return "timeout", st.get("pending") or {}


def _cdp_gate(batch_id: int, downloader=None):
    """Publisher gate: blocks on the FIRST paper of each PUBLISHER until the
    human confirms, keyed by the REGISTERED STRATEGY NAME - never by raw
    hostname. One supplier's article host, pdf-asset host and watermark host
    are the same supplier: the user confirms it once per batch (2026-09-16
    request), not once per hostname. Memory lives in the batch state, so a
    NEW batch (or a service restart) asks again - unless the human recorded a
    verdict; papers the human already marked are filtered out before the
    batch even starts.

    Polls confirmed/rejected sets (the source of truth) instead of trusting
    a one-shot Event: a confirm arriving while the worker was between
    papers used to be swallowed by the next event.clear().

    phase-9: the confirmation happens through the SAME panel the rest of the
    batch uses (status + page signals + buttons), and "跳过本篇" here skips
    THIS PAPER ONLY - the publisher stays unconfirmed so the next paper asks
    again. Widening to the whole supplier means ticking the remember box."""
    def gate(host: str) -> bool:
        st = _cdp_batches[batch_id]
        key = _publisher_of(host)
        if key in st["confirmed_domains"]:
            return True
        pid = st.get("current")
        st["pending_domain"] = host
        st["pending_key"] = key
        _open_panel(batch_id, pid, kind="domain_gate",
                    stage=st["items"].get(pid) or "打开出版商页面…",
                    page=_describe(downloader), publisher=key,
                    actions=("continue", "skip_paper", "cancel"),
                    waiting=True)
        decision, pend = _await_decision(batch_id)
        if decision == "stale_ui":
            # the page that is asking cannot render this panel: waiting would
            # look exactly like a hang (2026-09-20)
            _abort_stale_ui(batch_id, pid)
            return False
        # the panel is NOT closed on "continue": it stays mounted for this
        # paper so the download that follows is watched with 跳过本篇 at hand
        st["pending_domain"] = None
        st["pending_key"] = None
        st["pending_paper"] = None
        if st["cancelled"]:
            return False
        if decision == "continue":
            st["confirmed_domains"].add(key)
            # panel stays; only the buttons change - from here on the useful
            # action is "跳过本篇" (plus the same remember box)
            _open_panel(batch_id, pid, kind="running",
                        stage=st["items"].get(pid) or "下载中…",
                        publisher=key,
                        actions=("retry", "skip_paper", "cancel"))
            return True
        # per-paper skip (or nobody answered): this paper is dropped, the
        # publisher is NOT - the next one from it asks again
        note = pend.get("reason") or ""
        reason = (f"人工跳过(进入 {host} 时未确认)" if decision != "timeout"
                  else f"人工未响应({_HUMAN_WAIT_S / 60:.0f} 分钟), 自动跳过本次")
        _record_skip(pid, reason, note,
                     remember=bool(pend.get("remember")),
                     kind=pend.get("skip_kind"))
        st["skipped_paper"] = pid
        return False
    return gate


@app.get("/api/paper-skips")
def paper_skips() -> dict:
    """Papers the human marked as not obtainable ("记住这篇文献").

    Per paper by design: a publisher can serve both accessible and paid
    articles, so a supplier-level memory would silently skip the good ones."""
    return {"skips": db.paper_skips(), "kinds_allowed": db.SKIP_KINDS}


@app.delete("/api/paper-skips/{paper_id}")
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


@app.post("/api/cdp/batch/{batch_id}/decide")
def cdp_decide(batch_id: int, body: DecideBody) -> dict:
    """The human's answer to the panel.

    action: continue (出版商门:环境没问题,继续本篇)
            | retry (我在窗口里处理好了,重试本篇)
            | skip_paper (只跳过本篇) | cancel (结束整批)
    remember: also remember THIS PAPER ("记住这篇文献"), never the publisher.
    """
    st = _cdp_batches.get(batch_id)
    if not st:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    pend = st.get("pending")
    if not pend and body.action != "cancel":
        raise HTTPException(409, "nothing is waiting for a decision")
    if body.action not in ("continue", "retry", "skip_paper", "cancel"):
        raise HTTPException(422, "action must be continue|retry|skip_paper|cancel")
    if body.paper_id is not None and body.paper_id != pend.get("paper_id"):
        raise HTTPException(409, f"waiting on paper {pend.get('paper_id')}, "
                                 f"not {body.paper_id}")
    if pend is None:
        # batch-level stop: no card to answer, just stop everything
        st["cancelled"] = True
        st["event"].set()
        st["panel_event"].set()
        job_id = db.create_job("batch_cdp", None, "done",
                               "cancelled by the user from the task panel")
        return {"batch_id": batch_id, "action": "cancel", "job_id": job_id}
    if body.action == "continue" and "continue" not in pend["actions"]:
        raise HTTPException(422, "this panel does not offer continue")
    pend["remember"] = bool(body.remember)
    pend["skip_kind"] = body.kind or "other"    # the human picks it; never guessed
    if body.reason:
        pend["reason"] = body.reason.strip()[:200]
    pend["decision"] = body.action
    if body.action in ("retry", "skip_paper", "cancel"):
        # the panel is live for the whole batch, so this must also work while
        # the worker is inside a download (it is picked up at the next stage)
        pend["request"] = body.action
    if body.action == "cancel":
        st["cancelled"] = True
        st["event"].set()
    st["panel_event"].set()
    return {"batch_id": batch_id, "paper_id": pend.get("paper_id"),
            "action": body.action, "remember": pend["remember"],
            "kind": pend.get("skip_kind")}


@app.post("/api/cdp/batch/{batch_id}/confirm-domain")
def cdp_confirm_domain(batch_id: int, body: dict[str, Any]) -> dict:
    """Human confirms one publisher: {domain, ok: true|false}.
    ok=true -> continue with this publisher; ok=false -> skip this download.
    The publisher KEY (strategy name) is what gets remembered for the rest
    of the batch, so sibling hosts of the same supplier never re-prompt."""
    st = _cdp_batches.get(batch_id)
    if not st:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    domain = (body.get("domain") or "").strip()
    ok = bool(body.get("ok", True))
    if not domain:
        raise HTTPException(422, "domain required")
    key = st.get("pending_key") or domain
    if ok:
        st["confirmed_domains"].add(key)
    st["event"].set()
    # phase-9 bridge: the panel is the one wait mechanism, so a caller using
    # this older endpoint still answers it (ok=true -> continue, ok=false ->
    # skip THIS PAPER ONLY, which is what the panel's skip button means)
    pend = st.get("pending")
    if pend and not pend.get("decision"):
        pend["decision"] = "continue" if ok else "skip_paper"
        pend["skip_kind"] = pend.get("skip_kind") or "other"
        st["panel_event"].set()
    return {"batch_id": batch_id, "domain": domain, "publisher": key, "ok": ok}


@app.post("/api/cdp/batch/{batch_id}/cancel")
def cdp_cancel_batch(batch_id: int) -> dict:
    st = _cdp_batches.get(batch_id)
    if not st:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    st["cancelled"] = True
    st["event"].set()
    return {"batch_id": batch_id, "cancelled": True}


@app.get("/proxy.pac")
def proxy_pac() -> Response:
    """给 CDP Chrome 的 PAC:proxy_domains 里的出版商走代理,其余一律直连。

    极性是 2026-09-20 定的:机构权限多半按 IP 给,走代理反而丢权限
    (实测同一篇 ASME:走代理 = abstract 页、0 个 PDF 链接;直连 = 全文页)。
    只有 IOP 这类必须代理的出版商才列进 connectors.cdp.proxy_domains。
    必须走 HTTP 提供:Chrome 153 实测忽略 file:// 的 PAC。"""
    return Response(content=proxy_mod.pac_text(cfg),
                    media_type="application/x-ns-proxy-autoconfig")


@app.get("/api/version")
def api_version() -> dict:
    """The frontend asks for this on load and echoes it back on every poll, so
    the worker can tell whether the page in front of the user can render the
    panel at all (see _ui_build)."""
    return {"ui_build": _ui_build()}


@app.get("/api/cdp/batch/{batch_id}/progress")
def cdp_batch_progress(batch_id: int, ui: str | None = None) -> dict:
    st = _cdp_batches.get(batch_id)
    if not st:
        raise HTTPException(404, f"cdp batch {batch_id} not found")
    # a poll that identifies its frontend lets the worker know whether a panel
    # would actually be visible to the human on the other side
    if ui:
        st["ui_stale"] = (ui != _ui_build())
    pending = st["pending_domain"]
    return {
        "batch_id": batch_id, "state": st["state"], "total": st["total"],
        "done": st["done"], "current": st["current"],
        "items": st["items"],
        "pending_domain": pending,
        # phase-9 panel: richer than pending_domain - carries the paper's
        # status, what the browser shows, and which actions are allowed
        "pending": st.get("pending"),
        "detail": st.get("detail") or "",
        "ui_stale": bool(st.get("ui_stale")),
        "ui_build": _ui_build(),
        "skipped": st.get("skipped") or [],

        "unsupported_seen": st.get("unsupported_seen") or {},
        "action_required": ("decision" if st.get("pending")
                            else "confirm-domain" if pending else None),
        "cancelled": st["cancelled"],
        "results": st["results"][-20:],
    }


def _cdp_batch_run(batch_id: int, paper_ids: list[int]) -> None:
    """Worker: one shared visible Chrome, per-paper CDP download, gated."""
    from . import managed_v2 as mv2
    from .connectors import cdp as cdp_mod
    st = _cdp_batches[batch_id]
    downloader = None
    proxy_handle = None
    gate = None
    try:
        try:
            # 代理按需启停:必须在起 Chrome 之前确保代理可连(实测 2026-09-17:
            # IOP 直连停在 Radware 验证页 -> unsupported_publisher)。
            # 已经在监听的代理只复用、绝不接管。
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
            # the gate asks the panel, and the panel shows what the page looks
            # like -> it needs the downloader, so it is built after start().
            # connectors.cdp.domain_gate=false skips the first-visit prompt;
            # real Cloudflare/Imperva/captcha pages are detected in
            # download_via_doi and pause there instead (2026-11-09).
            gate = (_cdp_gate(batch_id, downloader)
                    if cfg.get("connectors.cdp.domain_gate", True) else None)
        except Exception as e:
            st["state"] = "error"
            st["items"] = {pid: "error: chrome failed to start" for pid in paper_ids}
            db._conn.execute(
                "UPDATE jobs SET status='error', detail=? WHERE id=?",
                (f"chrome start failed: {str(e)[:150]}", batch_id))
            db._conn.commit()
            return
        for pid in paper_ids:
            if st["cancelled"]:
                st["items"][pid] = "cancelled"
                continue
            st["current"] = pid
            st["items"][pid] = "opening"
            row = db.paper_row(pid) or {}
            doi = (row.get("doi") or "").strip()
            # the panel follows the batch: this paper's card replaces the
            # previous one, buttons (跳过本篇 / 结束整批) live from the start
            _open_panel(batch_id, pid, kind="running", stage="打开出版商页面…",
                        actions=("retry", "skip_paper", "cancel"))
            # short per-paper dir: row["folder"] can be a deep path, and the
            # publisher-supplied filename may be ~230 chars (SAGE #452) -
            # together they exceeded Windows' 260-char limit (FILE_FAILED,
            # 2026-11-08 batch). Only a NEW pdf in here is accepted, so the
            # directory name carries no meaning.
            out = cfg.root / "data" / "downloads" / f"p{pid}"

            def _report(stage: str, _pid: int = pid) -> None:
                st["items"][_pid] = stage   # live per-paper stage in the UI
                # the panel is live during the whole attempt, so a 跳过本篇 /
                # 重试本篇 pressed while the flow runs takes effect at the next
                # stage boundary instead of waiting for the attempt to end
                req = _consume_request(batch_id, _pid)
                if req in ("skip_paper", "cancel"):
                    raise _SkipRequested(req)
                if req == "retry":
                    raise _RetryRequested()

            try:
                attempts = 0
                while attempts <= _MAX_ATTEMPTS:
                    attempts += 1
                    st["skipped_paper"] = None
                    req = _consume_request(batch_id, pid)
                    if req in ("skip_paper", "cancel"):
                        raise _SkipRequested(req)
                    try:
                        result = downloader.download_via_doi(
                            doi, out, domain_gate=gate, progress=_report,
                            expect_title=row["title"] or "")
                    except _RetryRequested:
                        # the human dealt with the wall in the browser: run
                        # this paper's flow again (capped by _MAX_ATTEMPTS)
                        _report("重试中…")
                        continue
                    except _SkipRequested as skip:
                        # the human hit 跳过本篇/结束整批 while this paper ran
                        pend = st.get("pending") or {}
                        st["items"][pid] = "skipped_by_user"
                        st["skipped"].append(pid)
                        if skip.action == "cancel":
                            st["cancelled"] = True
                        else:
                            _record_skip(pid, "人工跳过(下载过程中,当前篇)",
                                         pend.get("reason") or "",
                                         remember=bool(pend.get("remember")),
                                         kind=pend.get("skip_kind"))
                        st["results"].append(
                            {"paper_id": pid, "status": "skipped_by_user",
                             "reason": "人工跳过(下载过程中)" if skip.action
                                       == "skip_paper" else "人工结束整批"})
                        break
                    status = result.get("status", "error")
                    if status == "downloaded":
                        # 入库是最后一公里,这里直接改状态、不消费面板请求:
                        # 原先调用 _report("landing") 会在用户恰在文件落盘后
                        # 点「重试本篇/跳过本篇」时抛 _RetryRequested/
                        # _SkipRequested,冒泡成整篇 error,已下好的 PDF 留在
                        # data/downloads/ 里没入库(2026-10-19 #952 paper 355)。
                        st["items"][pid] = "landing"
                        final = mv2.land_pdf(cfg, db, pid, Path(result["pdf_path"]))
                        db.upsert_file(pid, "pdf", final, final.name,
                                       imp.sha256_of(final),
                                       final.stat().st_size, "")
                        db.set_status(pid, pdf_status="available")
                        st["items"][pid] = "downloaded"
                        st["results"].append(
                            {"paper_id": pid, "status": "downloaded",
                             "pdf_path": str(final)})
                        break
                    if status == "cancelled" and st.get("skipped_paper") == pid:
                        # the gate dropped THIS paper: either the human chose
                        # "跳过本篇" (or an already-recorded paper skip)
                        # (both already wrote the job row + group membership).
                        # It must read as skipped_by_user, never as the
                        # batch-wide "cancelled" - the batch keeps going.
                        st["items"][pid] = "skipped_by_user"
                        st["skipped"].append(pid)
                        st["results"].append(
                            {"paper_id": pid, "status": "skipped_by_user",
                             "reason": "跳过本篇(出版商门/已记录判定)"})
                        break
                    if status == "cancelled":
                        st["items"][pid] = "cancelled"
                        break
                    # a skip that arrived while this paper was finishing
                    # (the human clicked just as it failed) still counts -
                    # dropping it would look like the button did nothing
                    late = _consume_request(batch_id, pid)
                    if late == "skip_paper":
                        pend = st.get("pending") or {}
                        _record_skip(pid, f"人工跳过({status},点击时本篇刚结束)",
                                     pend.get("reason") or "",
                                     remember=bool(pend.get("remember")),
                                     kind=pend.get("skip_kind"))
                        st["items"][pid] = "skipped_by_user"
                        st["skipped"].append(pid)
                        st["results"].append(
                            {"paper_id": pid, "status": "skipped_by_user",
                             "reason": f"人工跳过({status})"})
                        break
                    # silent failure (no pdf / verification not cleared /
                    # error): record it and move on. The panel shows the
                    # status live and 跳过本篇 is always clickable, so the
                    # human decides whether it is worth another look - no
                    # automatic paywall guessing, no waiting (user,
                    # 2026-09-20)
                    st["items"][pid] = status
                    st["results"].append(
                        {"paper_id": pid, "status": status,
                         "reason": (result.get("reason") or "")[:150]})
                    # collect unsupported publishers for the batch report:
                    # which suppliers are missing, with doi + sample title,
                    # so the user can later have an AI build strategies
                    if status == "unsupported_publisher":
                        seen = st.setdefault("unsupported_seen", {})
                        host = result.get("publisher_host") or "unknown"
                        seen.setdefault(host, {
                            "paper_id": pid, "doi": doi,
                            "title": (row.get("title") or "")[:90]})
                    # soft failures (error/no_pdf_link/unsupported/...) never
                    # hit the except branch - log them too, or they vanish
                    # with the service (the #258 lesson)
                    _append_batch_log(
                        cfg, f"batch #{batch_id} paper {pid} ({doi}) "
                             f"status={status} via={result.get('via', '-')} "
                             f"reason={result.get('reason', '')[:400]}")
                    break
            except Exception as e:
                import traceback
                tb = traceback.format_exc(limit=8)
                # swallow-nothing: a batch failure must stay diagnosable.
                # jobs.detail gets OVERWRITTEN by the next paper's progress
                # update, so the full traceback goes to an APPEND-ONLY log
                # file that survives service restarts.
                print(f"[cdp-batch #{batch_id}] paper {pid} FAILED:\n{tb}",
                      flush=True)
                _append_batch_log(
                    cfg, f"batch #{batch_id} paper {pid} ({doi}) "
                         f"FAILED:\n{tb}\n{'-'*70}")
                st["items"][pid] = f"error: {str(e)[:100]}"
                st["results"].append({"paper_id": pid, "status": "error",
                                      "reason": str(e)[:150],
                                      "traceback": tb[-700:]})
            done = sum(1 for v in st["items"].values()
                       if v not in ("queued", "opening", "human_verify")
                       and not v.startswith(("解析", "下载", "等待", "移入",
                                             "跳转", "打开", "出版商", "landing",
                                             "resolving", "viewing")))
            st["done"] = done
            # a transient "database is locked" here must NEVER kill the
            # whole worker (that froze every remaining paper at queued -
            # live 2026-09-15 #253). The detail line is cosmetic.
            try:
                if st.get("state") != "error":
                    db._conn.execute(
                        "UPDATE jobs SET detail=? WHERE id=?",
                        (f"total={st['total']} done={done} "
                         f"current={st['current']}", batch_id))
                    db._conn.commit()
            except Exception as db_e:
                print(f"[cdp-batch #{batch_id}] detail update skipped: {db_e}",
                      flush=True)
            # this paper is settled: drop its card, so the panel reads as
            # "下一张正在准备" instead of showing a finished paper's card
            _close_panel(batch_id)
        # an aborted batch (_abort_stale_ui) keeps its error state AND its
        # instruction: overwriting them with "done / total=x done=y" would
        # hide exactly what the user has to do next
        if st.get("state") == "error" and st.get("detail"):
            try:
                db._conn.execute(
                    "UPDATE jobs SET status='error', detail=? WHERE id=?",
                    (st["detail"], batch_id))
                db._conn.commit()
            except Exception:
                pass
        elif st.get("state") != "error":
            st["state"] = "done"
            try:
                db._conn.execute("UPDATE jobs SET status='done' WHERE id=?",
                                 (batch_id,))
                db._conn.commit()
            except Exception as db_e:
                print(f"[cdp-batch #{batch_id}] final status update skipped: "
                      f"{db_e}", flush=True)
        # per-batch unsupported-publisher report (user-requested collector)
        _write_unsupported_report(cfg, batch_id, st)
    except Exception as fatal:
        # worker-level death (db lock, chrome gone): mark the batch and say
        # so - remaining papers must not sit at queued forever
        import traceback
        tb = traceback.format_exc(limit=8)
        print(f"[cdp-batch #{batch_id}] WORKER DIED:\n{tb}", flush=True)
        _append_batch_log(cfg, f"batch #{batch_id} WORKER DIED: "
                               f"{fatal}\n{tb}\n{'-'*70}")
        for pid in paper_ids:
            v = st["items"].get(pid)
            if v in ("queued", "opening", "human_verify") or (
                    v and (v.startswith(("解析", "下载", "等待", "移入",
                                          "跳转", "打开", "出版商", "landing")))):
                st["items"][pid] = "worker_died_re-run"
        st["state"] = "error"
        try:
            db._conn.execute(
                "UPDATE jobs SET status='error', detail=? WHERE id=?",
                (f"worker died: {str(fatal)[:200]}", batch_id))
            db._conn.commit()
        except Exception:
            pass
    finally:
        st["current"] = None
        st["state"] = "done" if st.get("state") == "running" else st["state"]
        if downloader:
            try:
                downloader.stop()
            except Exception:
                pass
        # 收尾:只关本项目启动的代理,用户自己的代理进程不动
        proxy_mod.release_proxy(proxy_handle)


@app.post("/api/shutdown")
def api_shutdown() -> dict:
    """User-facing full stop from the web UI: cancel running batches, kill
    every dedicated-Chrome instance, then exit the server process.

    Closing the browser tab alone leaves uvicorn running (and on a network
    share an unkillable sqlite write can hold the db lock forever) - this
    endpoint is the clean OFF switch.

    Kills only the DEDICATED instances (`*cdp_profile*` in the command
    line); the user's own Chrome is never touched."""
    import threading
    import time as _t

    # chain-framework batches stop after the paper they are on (lithub/acquire)
    from .acquire import runner as _acquire_runner
    _acquire_runner.cancel_all()

    for st in _cdp_batches.values():
        st["cancelled"] = True
        st["event"].set()   # release any domain-gate wait immediately

    def _stop() -> None:
        _t.sleep(1.5)       # let the HTTP response reach the browser first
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
        os._exit(0)         # release the db lock with the process

    threading.Thread(target=_stop, daemon=True).start()
    return {"status": "shutting_down",
            "note": "batches cancelled, dedicated Chrome killed, server "
                    "exiting now - you can close this page"}


# ----------------- phase-5: groups / managed library / PDF upload ----------

class GroupBody(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: str = Field("manual", pattern="^(manual|smart|search)$")
    criteria: dict = Field(default_factory=dict)


@app.get("/api/groups")
def groups_list(kind: str = Query(None, pattern="^(manual|smart|search)$")) -> list[dict]:
    groups = db.list_groups()
    if kind:
        groups = [g for g in groups if g["kind"] == kind]
    return groups


@app.post("/api/groups")
def groups_create(body: GroupBody) -> dict:
    try:
        gid = db.create_group(body.name, body.kind, body.criteria)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"group_id": gid, **db.group_row(gid)}


@app.patch("/api/groups/{group_id}")
def groups_update(group_id: int, body: dict) -> dict:
    if not db.group_row(group_id):
        raise HTTPException(404, "group not found")
    if body.get("name"):
        db.rename_group(group_id, body["name"])
    if "criteria" in body and db.group_row(group_id)["kind"] == "smart":
        with db.tx() as c:
            c.execute("UPDATE groups SET criteria=? WHERE id=?",
                      (json.dumps(body["criteria"], ensure_ascii=False),
                       group_id))
    return db.group_row(group_id)


@app.delete("/api/groups/{group_id}")
def groups_delete(group_id: int) -> dict:
    ok = db.delete_group(group_id)
    if not ok:
        raise HTTPException(404, "group not found")
    return {"ok": True, "note": "分组已删除(仅解绑,文献未动)"}


class GroupPapersBody(BaseModel):
    paper_ids: list[int] = Field(min_length=1, max_length=500)
    action: str = Field("add", pattern="^(add|remove)$")


@app.post("/api/groups/{group_id}/papers")
def groups_papers(group_id: int, body: GroupPapersBody) -> dict:
    if not db.group_row(group_id):
        raise HTTPException(404, "group not found")
    n = (db.group_add_papers(group_id, body.paper_ids)
         if body.action == "add"
         else db.group_remove_papers(group_id, body.paper_ids))
    return {"changed": n}


class AdoptBody(BaseModel):
    paper_ids: list[int] | None = None   # None = all papers


@app.post("/api/library/adopt")
def library_adopt(body: AdoptBody) -> dict:
    """Copy pdf/md assets into the managed library, title-named (phase-8 §1).
    Idempotent by sha256; originals untouched; no DB row changes."""
    from . import managed_v2 as mv2
    if body.paper_ids is None:
        return mv2.migrate_all(cfg, db)
    stats = {"total": len(body.paper_ids), "pdf_copied": 0, "pdf_skipped": 0,
             "pdf_missing": 0, "md_copied": 0, "md_skipped": 0,
             "no_pdf_papers": [], "errors": []}
    for pid in body.paper_ids:
        try:
            r = mv2.migrate_paper(cfg, db, pid)
            if r["pdf"] == "copied":
                stats["pdf_copied"] += 1
            elif r["pdf"] == "skipped_same":
                stats["pdf_skipped"] += 1
            elif r["pdf"] in (None, "source_missing"):
                stats["pdf_missing"] += 1
            if r["md"] == "copied":
                stats["md_copied"] += 1
            elif r["md"] == "skipped_same":
                stats["md_skipped"] += 1
        except Exception as e:
            stats["errors"].append({"paper_id": pid, "detail": str(e)[:200]})
    return stats


@app.post("/api/library/migrate")
def library_migrate() -> dict:
    """Phase-8 §1.2 full migration: every paper's pdf -> data/library/{title}.pdf,
    md -> data/mineru/{title}.md (pure disk mirror, no DB row changes;
    idempotent by sha256). Returns copy/skip/missing stats + error list."""
    from . import managed_v2 as mv2
    stats = mv2.migrate_all(cfg, db)
    stats["bytes_library"] = sum(
        f.stat().st_size for f in mv2.library_root(cfg).glob("*.pdf")
        if f.is_file())
    stats["bytes_mineru"] = sum(
        f.stat().st_size for f in mv2.mineru_root(cfg).glob("*.md")
        if f.is_file())
    return stats


@app.get("/api/library/verify")
def library_verify() -> dict:
    """Phase-8 §1.2 consistency: title-named copy on disk OR resolvable
    source for every indexed pdf/md; missing counts must be 0."""
    from . import managed_v2 as mv2
    return mv2.verify_library(cfg, db)


@app.post("/api/import/pdf")
async def import_pdf(files: list[UploadFile] = File(...),
                     enrich: bool = Query(True)) -> dict:
    """Upload one or more PDFs -> managed library -> paper records.
    Dedup by sha256; folder key from the filename (auto -2 on conflict);
    metadata from filename heuristics + optional Crossref/OpenAlex."""
    from . import scanner as sc
    from .importer import sha256_of, enrich_from_remotes, FTS_MD_LIMIT

    results = []
    for up in files[:50]:
        name = up.filename or "unnamed.pdf"
        stem = sc.parse_name(Path(name).stem)
        data = await up.read()
        import hashlib
        sha = hashlib.sha256(data).hexdigest()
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


@app.post("/api/enrich/batch")
def enrich_batch(body: BatchEnrichBody) -> dict:
    """Batch DOI completion (phase-4): papers WITHOUT a doi, skipping CJK
    titles (Crossref weak coverage), Crossref+OpenAlex per paper, rate
    limited to <=10 calls/min (6s spacing), every call booked in api_usage.
    Elsevier never participates. Long-running: limit<=50 (<=5 min)."""
    import re as _re
    import time as _time
    cjk = _re.compile(r"[\u4e00-\u9fff]")
    todo = [r for r in db.list_papers(sort="year_desc")
            if not r["doi_normalized"]
            and (r["title"] or "")
            and not cjk.search(r["title"])]
    attempted = new_dois = 0
    results = []
    for r in todo[:body.limit]:
        if attempted and attempted % 10 == 0:
            _time.sleep(60)  # hard rate cap: <=10 crossref calls per minute
        elif attempted:
            _time.sleep(6)
        attempted += 1
        try:
            out = imp.enrich_from_remotes(
                db, r["id"],
                crossref_mailto=cfg.get("connectors.crossref.mailto"),
                openalex_mailto=cfg.get("connectors.openalex.mailto"))
            got = db.paper_row(r["id"])["doi_normalized"]
            if got:
                new_dois += 1
            results.append({"folder": r["folder"], "doi": got,
                            "crossref": out.get("crossref", {}).get("status"),
                            "openalex": out.get("openalex", {}).get("status")})
            db.reindex_fts(r["id"])
        except Exception as e:
            results.append({"folder": r["folder"], "error": str(e)[:150]})
    db.create_job("enrich_batch", None, "done",
                  f"attempted={attempted} new_dois={new_dois}")
    return {"attempted": attempted, "new_dois": new_dois,
            "remaining_unprocessed": max(0, len(todo) - body.limit),
            "results": results}


@app.get("/api/duplicates/files")
def duplicates_files(limit: int = Query(100, ge=1, le=2000)) -> dict:
    """Same-sha256 file groups (byte-identical copies across/inside papers)."""
    groups = db.duplicate_file_groups()
    return {"count": len(groups), "items": groups[:limit]}


@app.post("/api/merge/{keep_id}/{drop_id}")
def merge_papers(keep_id: int, drop_id: int) -> dict:
    """Merge drop into keep (human decision). Files move in the DATABASE only;
    originals on disk are untouched; empty fields are filled, never overwritten."""
    try:
        result = db.merge_papers(keep_id, drop_id)
    except ValueError as e:
        raise HTTPException(422, str(e))
    except KeyError:
        raise HTTPException(404, "paper not found")
    return result


@app.post("/api/files/{file_id}/status")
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


@app.get("/api/papers/{paper_id}/cite")
def paper_cite(paper_id: int,
               format: str = Query("bibtex", pattern="^(bibtex|gbt7714)$")) -> dict:
    row = _paper_or_404(paper_id)
    text = cite.to_bibtex(row) if format == "bibtex" else cite.to_gbt7714(row)
    return {"paper_id": paper_id, "format": format, "text": text}


@app.get("/api/export/citations")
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
    chunks = []
    for pid in id_list[:500]:
        row = db.paper_row(pid)
        if not row:
            continue
        row["authors"] = [r["name"] for r in db._conn.execute(
            "SELECT a.name FROM paper_authors pa JOIN authors a ON a.id=pa.author_id "
            "WHERE pa.paper_id=? ORDER BY pa.position", (pid,))]
        chunks.append(cite.to_bibtex(row) if format == "bibtex"
                      else cite.to_gbt7714(row))
    body = ("\n\n".join(chunks) + "\n") if chunks else ""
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


@app.get("/api/ai/status")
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


@app.post("/api/ai/{paper_id}/summarize")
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


@app.post("/api/ai/{paper_id}/keypoints")
def ai_keypoints(paper_id: int) -> dict:
    provider, md_text = _ai_guard(paper_id)
    system, user = ai_mod.build_keypoints_prompt(md_text or "(该文献暂无 Markdown 正文)")
    return _ai_endpoint(paper_id, "keypoints", system, user, store=True,
                        max_tokens=1536)


@app.post("/api/ai/{paper_id}/tags")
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


@app.get("/api/papers/{paper_id}/similar")
def similar_papers(paper_id: int, top: int = Query(5, ge=1, le=20)) -> dict:
    """Top-N similar papers with scores (title/abstract/keywords weighted
    token similarity + same-journal bonus; no external model dependency)."""
    _paper_or_404(paper_id)
    items = db.similar_papers(paper_id, top=top)
    return {"paper_id": paper_id, "count": len(items), "items": items,
            "method": "token-Jaccard(title 0.5/abstract 0.3/keywords 0.2)"
                      "+0.1 same-journal, CJK bigrams;无外部模型依赖"}


class AiAskBody(BaseModel):
    question: str = Field(min_length=2, max_length=2000)


# registered BEFORE the parameterized {paper_id}/ask route, otherwise
# "/api/ai/kb/ask" is captured as paper_id="kb" -> 422
@app.post("/api/ai/kb/ask")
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


@app.post("/api/ai/{paper_id}/ask")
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


def open_browser() -> None:  # used by start.bat flow via env flag
    if cfg.get("app.open_browser"):
        webbrowser.open(f"http://{cfg.get('app.host')}:{cfg.get('app.port')}")
