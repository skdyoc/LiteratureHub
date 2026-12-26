"""Non-destructive importer.

Guarantees (phase-01 requirement #3):
- never copies/moves/renames/deletes anything under the scanned roots;
- reads each paper folder, indexes every file with sha256/size/mtime;
- links pdf / full.md / images / layout.json by folder;
- extracts metadata locally, then enriches via real Crossref/OpenAlex calls
  (skippable, failures recorded, never fabricated);
- re-runs are idempotent (upsert by folder key + file identity).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from . import extract
from . import scanner
from .connectors import base as cbase
from .connectors import crossref, openalex
from .db import Database, now

FTS_MD_LIMIT = 400_000  # chars of markdown body fed into FTS

CROSSREF_TITLE_CONF = 0.9    # matched via title query (similarity-ranked)
OPENALEX_DOI_CONF = 0.95     # looked up by the paper's own DOI - strongest signal
TITLE_MATCH_MIN_OVERLAP = 0.3  # below this a remote record is treated as a different paper


def _token_overlap(a: str | None, b: str | None) -> float:
    import re as _re
    ta = {w for w in _re.split(r"\W+", (a or "").lower()) if len(w) > 2}
    tb = {w for w in _re.split(r"\W+", (b or "").lower()) if len(w) > 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta | tb), 1)


def sha256_of(path: Path, buf_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            b = f.read(buf_size)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


def file_kind(rel: Path) -> str:
    name = rel.name.lower()
    if name == "paper.pdf":
        return "pdf"
    if name == "full.md":
        return "md"
    if name == "source_name.txt":
        return "source_name"
    if name == "layout.json":
        return "layout"
    if name in ("content_list.json", "model.json", "middle.json"):
        return "layout"
    if rel.parent == Path("images"):
        return "image"
    return "other"


@dataclass
class PaperResult:
    folder: str
    created: bool
    files_new: int = 0
    files_seen: int = 0
    fields_set: dict = field(default_factory=dict)
    enrich: dict = field(default_factory=dict)
    link: str = ""               # pdf<->md linkage evidence, e.g. "stem-equality(1.0)"


@dataclass
class ImportReport:
    root: str
    scanned_at: str
    papers: list[PaperResult] = field(default_factory=list)
    duplicates: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    scan_stats: dict = field(default_factory=dict)
    cancelled: bool = False

    def to_dict(self) -> dict:
        data = {
            "root": self.root,
            "scanned_at": self.scanned_at,
            "papers": [vars(p) | {"fields_set": p.fields_set, "enrich": p.enrich}
                       for p in self.papers],
            "duplicates": self.duplicates,
            "errors": self.errors,
            "scan_stats": self.scan_stats,
            "cancelled": self.cancelled,
        }
        if hasattr(self, "managed"):
            data["managed"] = self.managed
        return data


def finalize_mineru_result(zip_path: Path, paper_id: int, db: Database,
                           managed_root: Path, folder_key: str) -> dict:
    """Close the MinerU loop: extract the result ZIP and land it as managed files.

    The scanned inputs are read-only, so converted artifacts are written to the
    managed library area (`data/library/{folder_key}/`), then indexed into the
    files table (full.md + images) and md_status flips to 'available'. The
    original ZIP is kept for traceability.
    """
    if getattr(db, "is_v2", False):
        # 2.0: Markdown reconversion is an AssetStore content operation; old
        # files stay untouched and new content uses {asset_id}.md + images/.
        from .asset_store import AssetStore, state_aware_call
        root = (managed_root.parent.parent
                if managed_root.name.lower() == "library"
                else managed_root.parent)
        store = AssetStore(None, db, root=root)
        zip_sha = sha256_of(zip_path)
        with tempfile.TemporaryDirectory() as td:
            with zipfile.ZipFile(zip_path) as zf:
                zf.extractall(td)
            tdp = Path(td)
            md_files = sorted(tdp.rglob("full.md")) or sorted(tdp.rglob("*.md"))
            if not md_files:
                raise FileNotFoundError(f"no markdown found inside {zip_path}")
            src_md = md_files[0]
            md_text = src_md.read_text(encoding="utf-8", errors="replace")
            img_dir = src_md.parent / "images"
            imgs = {f"images/{p.name}": p
                    for p in (sorted(img_dir.glob("*"))
                              if img_dir.is_dir() else []) if p.is_file()}
            res = state_aware_call(
                db, paper_id, "md", f"finalize-mineru:{paper_id}:{zip_sha}",
                lambda ik: store.md_reconvert(
                    paper_id=paper_id, md_text=md_text, images=imgs,
                    source="mineru", idempotency_key=ik,
                    caller_id="importer-finalize"))
        md_path = Path(str(res.get("origin_path") or res["path"]))
        return {"md_path": str(md_path), "images": int(res.get("images") or 0),
                "managed_dir": str(md_path.parent),
                "asset_id": res.get("md_asset_id"),
                "link_id": res.get("link_id")}
    target = managed_root / folder_key.replace("..", "__")
    target.mkdir(parents=True, exist_ok=True)
    landed: list[Path] = []
    with tempfile.TemporaryDirectory() as td:
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(td)
        tdp = Path(td)
        md_files = sorted(tdp.rglob("full.md")) or sorted(tdp.rglob("*.md"))
        if not md_files:
            raise FileNotFoundError(f"no markdown found inside {zip_path}")
        src_md = md_files[0]
        dst_md = target / "full.md"
        shutil.copyfile(src_md, dst_md)
        landed.append(dst_md)
        for img in sorted((src_md.parent / "images").glob("*")) if (
                src_md.parent / "images").is_dir() else []:
            dst_img = target / "images" / img.name
            dst_img.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(img, dst_img)
            landed.append(dst_img)

    ts = now()
    for f in landed:
        rel = f.relative_to(target).as_posix()
        kind = "md" if f.name == "full.md" else "image"
        db.upsert_file(paper_id, kind, f, rel, sha256_of(f), f.stat().st_size, ts)
    db.set_status(paper_id, md_status="available")
    md_text = (target / "full.md").read_text(encoding="utf-8", errors="replace")
    db.reindex_fts(paper_id, md_body=md_text[:FTS_MD_LIMIT])
    return {"md_path": str(target / "full.md"),
            "images": len(landed) - 1,
            "managed_dir": str(target)}


def _record_scanned_file(db: Database, paper_id: int, kind: str, path: Path,
                         rel: str, sha: str, size: int,
                         mtime: str) -> bool:
    """Index one scanned file (True = new DB row in this call).

    Schema v2 goes through AssetStore's external-scan entry point, which
    records the original path in asset_origins and never moves the file.  A
    repeated scan of unchanged content creates no new asset/row.
    """
    if not getattr(db, "is_v2", False):
        return db.upsert_file(paper_id, kind, path, rel, sha, size, mtime)
    from .asset_store import AssetStore, state_aware_call
    store = AssetStore(None, db, root=None)
    key = f"import-scan:{paper_id}:{kind}:{rel}:{sha}:{size}"
    try:
        had = bool(db._conn.execute(
            "SELECT 1 FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
            "WHERE pa.paper_id=? AND pa.status<>'superseded' AND a.kind=? "
            "AND pa.rel_path=? AND a.sha256=? LIMIT 1",
            (paper_id, kind, rel, sha)).fetchone())
    except Exception:
        had = False
    res = state_aware_call(
        db, paper_id, kind, key,
        lambda ik: store.observe_file(
            paper_id=paper_id, path=path, kind=kind, rel_path=rel,
            sha256=sha, size=size, mtime=mtime, source="importer",
            refresh_status=False, idempotency_key=ik, caller_id="importer"))
    return bool(res.get("created")) and not had


def _apply_local(db: Database, paper_id: int, source_name: str,
                 md_text: str | None) -> dict:
    fields = extract.extract_paper(source_name, md_text)
    applied = {}
    for name, (value, conf, src) in fields.items():
        if value in (None, "", []):
            continue
        if db.set_field(paper_id, name, value, src, conf):
            applied[name] = {"source": src, "confidence": conf}
    return applied


def _apply_candidate(db: Database, paper_id: int, cand: dict,
                     source: str, confidence: float) -> dict:
    applied = {}
    mapping = {
        "title": "title", "authors": "authors", "year": "year", "doi": "doi",
        "journal": "journal", "volume": "volume", "issue": "issue",
        "pages": "pages", "abstract": "abstract",
    }
    for key, field in mapping.items():
        v = cand.get(key)
        if v in (None, "", []):
            continue
        if db.set_field(paper_id, field, v, source, confidence):
            applied[field] = {"source": source, "confidence": confidence}
    return applied


def find_paper_dirs(root: Path) -> list[Path]:
    """Recursively find paper folders under root.

    A paper folder = a directory that directly contains paper.pdf or full.md.
    Sub-folders of an accepted paper folder (e.g. its images/) are not
    re-scanned, so nested/unrelated trees both work.
    """
    found: list[Path] = []
    for dirpath, dirnames, _files in os.walk(root):
        here = Path(dirpath)
        if (here / "paper.pdf").is_file() or (here / "full.md").is_file():
            found.append(here)
            dirnames[:] = []  # do not descend into this paper's own subfolders
        else:
            dirnames[:] = [d for d in dirnames if not d.startswith(".")
                           and d not in {"__pycache__", ".pytest_cache"}]
    return sorted(found)


def import_root(root: Path, db: Database, enrich: bool = True,
                crossref_mailto: str | None = None,
                openalex_mailto: str | None = None, *,
                should_cancel=None) -> ImportReport:
    # abspath (NOT resolve()): keep mapped-drive letters like F:\ as-is.
    # Path.resolve() would rewrite them to UNC (\\server\share\...) which
    # breaks path_map matching when the package moves between machines.
    root = Path(os.path.abspath(root))
    report = ImportReport(root=str(root),
                          scanned_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    groups, pdf_cands, scan_stats = scanner.walk_candidates(root)
    if should_cancel is not None and should_cancel():
        report.cancelled = True
        report.scan_stats = scan_stats
        return report
    plans = scanner.link(pdf_cands, groups)
    report.scan_stats = {**scan_stats,
                         "groups": len(groups), "pdf_candidates": len(pdf_cands),
                         "plans": len(plans),
                         "linked": sum(1 for p in plans if p.pdf and p.group)}

    total_files = 0
    for plan in plans:
        if should_cancel is not None and should_cancel():
            report.cancelled = True
            break
        try:
            res = _import_plan(plan, root, db, enrich, crossref_mailto, openalex_mailto)
            report.papers.append(res)
            total_files += res.files_seen
        except Exception as e:  # keep scanning; record honestly
            report.errors.append(f"{plan.key}: {type(e).__name__}: {e}")

    db.record_import(str(root), len(report.papers), total_files,
                     "non-destructive scan"
                     + (f" [{len(plans)} plans, linked={report.scan_stats['linked']}]")
                     + (" + enrich" if enrich else ""))
    report.duplicates = db.duplicate_report()
    return report


def enrich_from_remotes(db: Database, paper_id: int,
                        crossref_mailto: str | None = None,
                        openalex_mailto: str | None = None) -> dict:
    """Real Crossref + OpenAlex enrichment with a title-similarity guard.

    A remote record whose title barely overlaps the local title is treated as
    a different paper (e.g. a DOI picked from a cited reference) and is NOT
    applied - recorded honestly instead.
    """
    out: dict = {}
    row = db.paper_row(paper_id)
    local_title = row["title"] or ""
    try:
        db.record_api_call("crossref", paper_id, "query_by_title")
        cands = crossref.query_by_title(local_title, mailto=crossref_mailto)
        if cands and _token_overlap(cands[0]["title"], local_title) >= TITLE_MATCH_MIN_OVERLAP:
            applied = _apply_candidate(db, paper_id, cands[0], "crossref", CROSSREF_TITLE_CONF)
            out["crossref"] = {"status": "ok",
                               "matched_title": cands[0]["title"][:120],
                               "applied": applied or "no missing fields"}
        else:
            out["crossref"] = {"status": "no_match"}
    except cbase.ConnectorError as e:
        out["crossref"] = {"status": "error", "detail": str(e)[:200]}
    try:
        doi = db.paper_row(paper_id)["doi"]
        if doi:
            db.record_api_call("openalex", paper_id, "get_by_doi")
            cand = openalex.get_by_doi(doi, mailto=openalex_mailto)
            # DOI-exact match: skip title-overlap guard (DOI is a stronger
            # identifier than token similarity - local title may be garbage
            # from a filename heuristic)
            if cand:
                applied = _apply_candidate(db, paper_id, cand, "openalex", OPENALEX_DOI_CONF)
                out["openalex"] = {"status": "ok",
                                   "cited_by": cand.get("cited_by"),
                                   "is_oa": cand.get("is_oa"),
                                   "applied": applied or "no missing fields"}
            elif cand:
                out["openalex"] = {"status": "suspicious_match",
                                   "detail": "doi points to a different title; "
                                             "not applied (needs human review)"}
            else:
                out["openalex"] = {"status": "no_match"}
        else:
            out["openalex"] = {"status": "skipped_no_doi"}
    except cbase.ConnectorError as e:
        out["openalex"] = {"status": "error", "detail": str(e)[:200]}
    return out


def _kind_for(rel: Path, name: str) -> str:
    """File classification inside a scanned group (rel path from group root)."""
    lower = name.lower()
    if lower == "full.md":
        return "md"
    if lower == "source_name.txt":
        return "source_name"
    if rel.parent == Path("images"):
        return "image"
    if lower.endswith(".pdf"):
        return "pdf"
    if lower.endswith(".json"):
        return "layout"
    return "other"


def _import_plan(plan: scanner.PaperPlan, root: Path, db: Database, enrich: bool,
                 crossref_mailto: str | None, openalex_mailto: str | None) -> PaperResult:
    paper_id, created = db.upsert_paper(plan.key, import_root=str(root))
    res = PaperResult(folder=plan.key, created=created)
    if plan.match:
        res.link = f"{plan.match['method']}({plan.match['score']})"

    md_text: str | None = None

    # ---- files from the pdf candidate ------------------------------------
    if plan.pdf:
        f = plan.pdf.path
        stat = f.stat()
        res.files_seen += 1
        if _record_scanned_file(
                db, paper_id, "pdf", scanner.storage_path(f), f.name,
                sha256_of(f), stat.st_size,
                datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                .isoformat(timespec="seconds")):
            res.files_new += 1

    # ---- files from the group (whole subtree belongs to the paper) --------
    if plan.group:
        for f in sorted(plan.group.files_root.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(plan.group.files_root)
            kind = _kind_for(rel, f.name)
            stat = f.stat()
            res.files_seen += 1
            if _record_scanned_file(
                    db, paper_id, kind, scanner.storage_path(f),
                    rel.as_posix(), sha256_of(f), stat.st_size,
                    datetime.fromtimestamp(stat.st_mtime, timezone.utc)
                    .isoformat(timespec="seconds")):
                res.files_new += 1
            if plan.group.full_md and f == plan.group.full_md:
                md_text = f.read_text(encoding="utf-8", errors="replace")

    has_pdf = bool(plan.pdf) or (plan.group is not None and any(
        f.suffix.lower() == ".pdf" for f in plan.group.files_root.rglob("*.pdf")))
    db.set_status(paper_id,
                  pdf_status="available" if has_pdf else "missing",
                  md_status="available" if plan.group and plan.group.full_md
                  else "missing")

    # ---- local metadata: filename style parsing + markdown heuristics -----
    if plan.group and (plan.group.files_root / "source_name.txt").is_file():
        name_for_parse = extract.read_source_name(plan.group.files_root)
    elif plan.pdf:
        name_for_parse = plan.pdf.stem
    elif plan.group:
        name_for_parse = strip_name(plan.group.key_dir.name)
    else:  # pragma: no cover - plans always carry pdf or group
        name_for_parse = plan.key
    parsed = scanner.parse_name(name_for_parse)
    if parsed.title:
        db.set_field(paper_id, "title", parsed.title, "filename", parsed.confidence)
        res.fields_set["title"] = {"source": "filename", "confidence": parsed.confidence}
    if parsed.year:
        db.set_field(paper_id, "year", parsed.year, "filename", parsed.confidence)
        res.fields_set["year"] = {"source": "filename", "confidence": parsed.confidence}
    if parsed.authors:
        db.set_field(paper_id, "authors", parsed.authors, "filename", 0.45)
        res.fields_set["authors"] = {"source": "filename", "confidence": 0.45}
    if md_text:
        hint = parsed.title
        c = extract.Candidates()
        if hint:
            c.title.append((hint, parsed.confidence))
        extract.from_markdown(md_text, c, hint_title=hint)
        best = extract.best(c)
        for name, (value, conf, src) in best.items():
            if value in (None, "", []):
                continue
            if db.set_field(paper_id, name, value, src, conf):
                res.fields_set.setdefault(name, {"source": src, "confidence": conf})

    if enrich:
        res.enrich.update(enrich_from_remotes(db, paper_id,
                                              crossref_mailto=crossref_mailto,
                                              openalex_mailto=openalex_mailto))

    if getattr(db, "is_v2", False):
        # Metadata-only refresh: the body was rebuilt by AssetStore when the
        # Markdown file was observed (or stays as the prior generation).
        db.reindex_metadata(paper_id)
    else:
        db.reindex_fts(paper_id, md_body=md_text[:FTS_MD_LIMIT] if md_text is not None else None)
    # (phase-7 auto-copy moved to the API layer — importer stays pure;
    #  see main.py run_import / import_pdf which use the correct cfg)
    return res


def strip_name(dirname: str) -> str:
    from .scanner import strip_machine_suffix
    return strip_machine_suffix(dirname)


def report_markdown(report: ImportReport, out_root_label: str = "inputs") -> str:
    lines = [
        "# LiteratureHub import report",
        "",
        f"- scanned root: `{report.root}`",
        f"- scanned at (UTC): {report.scanned_at}",
        f"- papers: {len(report.papers)}  errors: {len(report.errors)}",
        f"- duplicate files (same sha256 across papers): "
        f"{len(report.duplicates.get('duplicate_files', []))}",
        f"- duplicate DOIs: {len(report.duplicates.get('duplicate_dois', []))}",
        "",
        "| folder | new? | files seen/new | fields set locally | crossref | openalex |",
        "|---|---|---|---|---|---|",
    ]
    for p in report.papers:
        fields = ", ".join(p.fields_set.keys()) or "-"
        cr = p.enrich.get("crossref", {}).get("status", "-")
        oa = p.enrich.get("openalex", {}).get("status", "-")
        lines.append(f"| {p.folder} | {'new' if p.created else 'existing'} | "
                     f"{p.files_seen}/{p.files_new} | {fields} | {cr} | {oa} |")
    if report.errors:
        lines += ["", "## errors", ""] + [f"- {e}" for e in report.errors]
    lines += ["", f"(metadata.json is export-only; database is the source of truth; "
                  f"no file under `{out_root_label}` was modified)"]
    return "\n".join(lines) + "\n"


def report_json_path(report: ImportReport) -> str:
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2, default=str)
