"""Import / enrichment service (folder import, PDF-less smart enrich, remote enrich)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .. import classify as clf
from .. import importer as imp
from . import assets as assets_service
from . import papers as papers_service


def allowed_import_roots(cfg, db) -> list[Path]:
    """Roots the AI import_paper tool may read (never arbitrary local paths).

    Sources (resolved to canonical absolute paths):
    - ``ai_tools.allowed_import_roots`` (structural allow-list in config)
    - ``library.default_root``
    - values of ``path_map`` (existing literature roots)
    - import roots already recorded by papers in this database
    """
    cands: list[str] = []
    raw = cfg.get("ai_tools.allowed_import_roots") or []
    if isinstance(raw, str):
        raw = [raw]
    if isinstance(raw, (list, tuple)):
        cands.extend(str(x) for x in raw if str(x).strip())
    default_root = cfg.get("library.default_root")
    if default_root:
        cands.append(str(default_root))
    pm = cfg.get("path_map") or {}
    if isinstance(pm, dict):
        cands.extend(str(v) for v in pm.values() if str(v).strip())
    try:
        for row in db._conn.execute(
                "SELECT DISTINCT import_root FROM papers WHERE import_root IS NOT NULL "
                "AND import_root <> ''"):
            cands.append(str(row[0]))
    except Exception:
        pass
    out: list[Path] = []
    seen: set[str] = set()
    root = Path(getattr(cfg, "root", ".") or ".")
    for c in cands:
        try:
            raw = Path(str(c))
            if not raw.is_absolute():
                raw = root / raw
            p = raw.resolve()
        except OSError:
            continue
        if not p.is_dir():
            continue
        key = os.path.normcase(str(p))
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def check_import_root_allowed(cfg, db, root: str) -> Path:
    """Resolve *root* and require it to sit inside an allowed import root."""
    requested = Path(os.path.abspath(str(root))).resolve()
    allowed_roots = allowed_import_roots(cfg, db)
    for allowed in allowed_roots:
        try:
            if requested == allowed or requested.is_relative_to(allowed):
                return requested
        except (OSError, ValueError):
            continue
    raise PermissionError(
        f"import root not allowed for AI tools: {requested}; allowed roots: "
        + (", ".join(str(p) for p in allowed_roots)
           or "(none - set ai_tools.allowed_import_roots or library.default_root)"))


def import_folder(cfg, db, root: str, enrich: bool | None = None, *,
                  should_cancel=None):
    """Non-destructive folder import and optional verified managed adoption."""
    r = Path(os.path.abspath(root))
    if not r.is_dir():
        raise ValueError(f"not a directory: {root}")
    if enrich is None:
        enrich = bool(cfg.get("import_defaults.enrich", True))
    report = imp.import_root(
        r, db, enrich=bool(enrich),
        crossref_mailto=cfg.get("connectors.crossref.mailto"),
        openalex_mailto=cfg.get("connectors.openalex.mailto"),
        should_cancel=should_cancel)
    report.managed = {"copied": [], "skipped": [], "missing": [], "errors": []}
    for p in report.papers:
        if report.cancelled or (should_cancel is not None and should_cancel()):
            report.cancelled = True
            break
        prow = db._conn.execute(
            "SELECT id FROM papers WHERE import_root=? AND folder=?",
            (str(r), p.folder)).fetchone()
        if not prow:
            continue
        pid = int(prow["id"])
        if p.created:
            row = db.paper_row(pid) or {}
            md_text = None
            fmd = db.get_file(pid, "md")
            if fmd:
                try:
                    fp, _ = assets_service.resolve_file(cfg, db, pid, "md")
                    md_text = fp.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    md_text = None
            stem = row["folder"].split("/")[-1]
            classify_and_set(db, pid, stem, md_text)
            if clf.parse_bibtex_filename(stem) or clf.detect_truncation(stem):
                smart_title_fixup(db, pid, stem)
            db.reindex_metadata(pid)
        if cfg.get("app.manage_files", "copy") != "copy":
            continue
        if should_cancel is not None and should_cancel():
            report.cancelled = True
            break
        from ..managed_v2 import migrate_paper as _mp
        try:
            adopted = _mp(cfg, db, pid)
            for kind in ("pdf", "md"):
                status = adopted.get(kind)
                if status in ("copied", "reused"):
                    report.managed["copied"].append({"paper_id": pid, "kind": kind, "status": status})
                elif status in ("already_managed", "skipped_same", "skipped_family"):
                    report.managed["skipped"].append({"paper_id": pid, "kind": kind, "status": status})
                elif status in ("source_missing", "missing_record"):
                    report.managed["missing"].append({"paper_id": pid, "kind": kind, "status": status})
            for error in adopted.get("errors", []):
                report.managed["errors"].append({"paper_id": pid, "error": str(error)})
                report.errors.append(f"managed paper {pid}: {error}")
        except Exception as exc:
            msg = f"managed paper {pid}: {type(exc).__name__}: {exc}"
            report.managed["errors"].append({"paper_id": pid, "error": msg})
            report.errors.append(msg)
    return report


def enrich_paper(cfg, db, paper_id: int) -> dict:
    papers_service.paper_or_404(db, paper_id)
    result = imp.enrich_from_remotes(
        db, paper_id,
        crossref_mailto=cfg.get("connectors.crossref.mailto"),
        openalex_mailto=cfg.get("connectors.openalex.mailto"))
    db.reindex_fts(paper_id)
    return result


def enrich_smart(cfg, db, paper_id: int) -> dict:
    """智能补齐（双路径）：
    A. Elsevier Scopus TITLE 搜索 —— 按标题精确查 Scopus 补缺字段
       （journal/doi/year/authors，source=elsevier 0.95）；
    B. 路径 A 后仍缺的字段 -> 读取该文献的 Markdown（受管库或原始路径）
       -> DeepSeek（connectors.ai，Anthropic 格式）识别元数据
       （source=ai 0.6，manual 永不被覆盖）。
    """
    import json as _json
    import re as _re
    row = papers_service.paper_or_404(db, paper_id)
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
        from ..managed_v2 import _managed_md_path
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
        from ..connectors.ai import AiProvider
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
    missing = _missing(papers_service.paper_or_404(db, paper_id))
    b = {}
    if missing:
        md_text = _read_md()
        if md_text:
            b = _enrich_deepseek(md_text)
        else:
            b = {"error": "no markdown available for this paper"}
    # elsevier/ai metadata writes mark metadata_status stale; refresh the FTS
    # metadata columns now (body/body_status untouched).
    db.reindex_metadata(paper_id)
    return {"paper_id": paper_id, "elsevier": a, "deepseek": b,
            "remaining": _missing(papers_service.paper_or_404(db, paper_id))}


def classify_and_set(db, paper_id: int, filename_stem: str,
                     md_text: str | None) -> None:
    row = db.paper_row(paper_id) or {}
    kind, conf, evidence = clf.classify_paper(
        filename_stem, md_text, row.get("journal"),
        has_title=bool(row.get("title")), has_doi=bool(row.get("doi")))
    db.set_field(paper_id, "kind", kind, "heuristic", conf)
    db.create_job("classify", paper_id, "done",
                  f"kind={kind} conf={conf} evidence={';'.join(evidence)}")


def smart_title_fixup(db, paper_id: int, stem: str) -> None:
    """BibTeX-style filename or truncation: never keep the author/garbage as
    title; try fuzzy completion via Crossref/OpenAlex with threshold."""
    from ..connectors import crossref as cr, openalex as oa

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
            if getattr(db, "is_v2", False):
                from .. import indexing as _indexing
                _indexing.mark_metadata_stale_in_tx(c, paper_id)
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
