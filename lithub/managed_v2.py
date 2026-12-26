"""Managed library compatibility layer.

2.0 (schema v2, ``db.is_v2``): content is stored by AssetStore as immutable
``data/library/{asset_id}.pdf`` / ``data/mineru/{asset_id}.md`` with
``{asset_id}_images/``; titles are display-only metadata and existing files
stay where they were.  The helpers here delegate to AssetStore / active
``paper_assets`` links and never rename a file after a title edit.

Legacy v1 (unmigrated database): the phase-7b/8 title-named copy behaviour is
kept below until the explicit backup-first migration is run.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import threading
from pathlib import Path

from .config import Config
from .db import Database
from .importer import sha256_of

_LP_PREFIX = "\\\\?\\"
_UNC_LP_PREFIX = "\\\\?\\UNC\\"
# keep as much of the title as NTFS allows: filename hard limit is 255,
# \\?\ long paths only lift the 260-char TOTAL path limit
_MAX_FILENAME = 240
# Measured on this tree (Win10, NTFS): plain paths still open a file at 259
# chars, but CreateDirectory gives WinError 206 from 248 up - and 250 was the
# old threshold, so a 180-char title's "{title}_images" directory landed in
# the dead zone (paper #215, the whole batch's convert failing on mkdir).
# 240 keeps every plain path below the mkdir cliff with margin to spare.
_LONG_THRESHOLD = 240
_LAND_LOCK = threading.Lock()   # serialise same-title land races


def _root_canonical(path: Path) -> str:
    """Canonical plain-form path used for the escape check.

    The long-path prefix must come off first: Path.resolve() KEEPS a `\\\\?\\`
    prefix (verified on Win10/NTFS), while _safe_path compares against the
    stripped form - leaving it on made every long-pathed directory look like
    "path escapes root" when a child was added to it."""
    s = str(path)
    if s.lower().startswith(_UNC_LP_PREFIX.lower()):
        s = "\\\\" + s[len(_UNC_LP_PREFIX):]
    elif s.startswith(_LP_PREFIX):
        s = s[len(_LP_PREFIX):]
    try:
        return str(Path(s).resolve()).replace("/", "\\").rstrip("\\")
    except OSError:
        return s.replace("/", "\\").rstrip("\\")


def _to_long_path(path_str: str) -> str:
    from . import pathnorm
    return pathnorm.add_long_prefix(path_str)


def _sanitize_filename(title: str, fallback: str) -> str:
    from . import pathnorm
    t = (title or "").strip() or (fallback or "").strip() or "untitled"
    t = re.sub(r'[<>:"/\\|?*]', "_", t)
    t = t.strip(" .")
    t = re.sub(r"[_\s]{2,}", "_", t)
    t = pathnorm.truncate_utf16(t, _MAX_FILENAME)
    return t or "untitled"


def _unique_name(directory: Path, base: str, ext: str) -> Path:
    candidate = directory / (base + ext)
    n = 2
    while candidate.exists():
        candidate = directory / (f"{base}-{n}{ext}")
        n += 1
    return candidate


def _safe_path(directory: Path, filename: str) -> Path:
    from . import pathnorm
    full = str(directory / filename)
    p = directory / filename
    try:
        pathnorm.ensure_within(directory, p)
    except pathnorm.PathValidationError as e:
        raise ValueError(f"path escapes root: {filename}") from e
    if len(full) > _LONG_THRESHOLD:
        return Path(pathnorm.add_long_prefix(full))
    try:
        return p.resolve()
    except OSError:
        # resolve() can fail on transient SMB states; the filename is
        # sanitized already, so the joined path is safe to use
        return p


def library_root(cfg: Config) -> Path:
    return cfg.root / "data" / "library"


def mineru_root(cfg: Config) -> Path:
    return cfg.root / "data" / "mineru"


def _paper_title(db: Database, paper_id: int) -> tuple[str, str]:
    """Return (title, folder_last_segment) for naming."""
    row = db.paper_row(paper_id)
    if not row:
        raise KeyError(f"paper {paper_id} not found")
    title = (row["title"] or "").strip()
    fallback = row["folder"].split("/")[-1]
    return title, fallback


def _v2_asset_path(cfg: Config, db: Database, paper_id: int,
                   kind: str) -> Path | None:
    """Current active asset path for a paper/kind (schema v2)."""
    rows = db._conn.execute(
        "SELECT a.* FROM paper_assets pa JOIN assets a ON a.asset_id=pa.asset_id "
        "WHERE pa.paper_id=? AND a.kind=? AND pa.status<>'superseded' "
        "ORDER BY CASE pa.role WHEN 'primary' THEN 0 ELSE 1 END, pa.link_id",
        (paper_id, kind)).fetchall()
    from .asset_store import AssetStore
    store = AssetStore(cfg, db)
    for row in rows:
        p = store.resolve_asset_path(dict(row), mapped=False)
        if p:
            return p
    return None


def _managed_pdf_path(cfg: Config, db: Database, paper_id: int) -> Path | None:
    if db.is_v2:
        return _v2_asset_path(cfg, db, paper_id, "pdf")
    row = db.get_file(paper_id, "pdf")
    if not row:
        return None
    explicit = row["managed_name"] if "managed_name" in row.keys() else None
    if not explicit and Path(row["path"]).parent.resolve() == library_root(cfg).resolve():
        explicit = Path(row["path"]).name
    if explicit:
        p = _safe_path(library_root(cfg), Path(explicit).name)
        if p.is_file():
            return p
    title, fallback = _paper_title(db, paper_id)
    filename = _sanitize_filename(title, fallback) + ".pdf"
    d = library_root(cfg)
    d.mkdir(parents=True, exist_ok=True)
    return _safe_path(d, filename)


def _managed_md_path(cfg: Config, db: Database, paper_id: int) -> Path | None:
    if db.is_v2:
        return _v2_asset_path(cfg, db, paper_id, "md")
    row = db.get_file(paper_id, "md")
    if not row:
        return None
    explicit = row["managed_name"] if "managed_name" in row.keys() else None
    if not explicit and Path(row["path"]).parent.resolve() == mineru_root(cfg).resolve():
        explicit = Path(row["path"]).name
    if explicit:
        p = _safe_path(mineru_root(cfg), Path(explicit).name)
        if p.is_file():
            return p
    title, fallback = _paper_title(db, paper_id)
    filename = _sanitize_filename(title, fallback) + ".md"
    d = mineru_root(cfg)
    d.mkdir(parents=True, exist_ok=True)
    return _safe_path(d, filename)


def _resolve_src(cfg: Config, path_str: str) -> Path | None:
    p = Path(path_str)
    if p.is_file():
        return p
    p = cfg.map_path(path_str)
    if p.is_file():
        return p
    return None


def _family_sha_hit(directory: Path, stem: str, ext: str, sha: str) -> bool:
    """True when ANY {stem}.ext / {stem}-N.ext sibling already holds sha.

    Idempotency must survive the -2/-3 conflict suffixes: a later migrate
    run has to find the copy an earlier run made under a suffixed name,
    otherwise every rerun would pile up another variant (observed on the
    authoritative library: repeated titles with different source shas)."""
    import glob as _glob
    for cand in _glob.glob(_to_long_path(str(directory / (stem + "*" + ext)))):
        name = Path(cand).name
        if name != f"{stem}{ext}" and not re.fullmatch(
                rf"{re.escape(stem)}-\d+{re.escape(ext)}", name):
            continue
        try:
            if sha256_of(Path(cand)) == sha:
                return True
        except OSError:
            continue
    return False


def _family_exists(directory: Path, stem: str, ext: str) -> bool:
    """True when any {stem}.ext / {stem}-N.ext sibling exists at all."""
    import glob as _glob
    return bool(_glob.glob(_to_long_path(str(directory / (stem + "*" + ext)))))


def migrate_paper(cfg: Config, db: Database, paper_id: int) -> dict:
    """Copy external PDF/Markdown and component assets into managed v2 storage."""
    result = {"paper_id": int(paper_id), "pdf": None, "md": None,
              "images_copied": 0, "components_copied": 0, "errors": []}
    if db.is_v2:
        from .asset_store import AssetStore
        return AssetStore(cfg, db, root=cfg.root).adopt_paper_assets(paper_id)

    # Legacy v1 path remains compatible with the old managed mirror.
    for kind in ("pdf", "md"):
        pf = db.get_file(paper_id, kind)
        if not pf:
            continue
        src = _resolve_src(cfg, pf["path"])
        if src:
            d = library_root(cfg) if kind == "pdf" else mineru_root(cfg)
            d.mkdir(parents=True, exist_ok=True)
            stem = title_stem(db, paper_id)
            ext = ".pdf" if kind == "pdf" else ".md"
            if _family_sha_hit(d, stem, ext, pf["sha256"]):
                result[kind] = "skipped_same"
            elif _family_exists(d, stem, ext):
                result[kind] = "skipped_family"
                with db.tx() as c:
                    c.execute("UPDATE files SET managed_name=? WHERE paper_id=? AND kind=?",
                              (next(Path(x).name for x in __import__('glob').glob(str(d / (stem + "*" + ext)))), paper_id, kind))
            else:
                dst = _safe_path(d, stem + ext)
                shutil.copyfile(str(src), str(dst))
                with db.tx() as c:
                    c.execute("UPDATE files SET managed_name=? WHERE paper_id=? AND kind=?",
                              (dst.name, paper_id, kind))
                result[kind] = "copied"
        else:
            result[kind] = "source_missing"
    return result


def migrate_all(cfg: Config, db: Database) -> dict:
    papers = db.list_papers(sort="title_asc")
    stats = {"total": len(papers), "pdf_copied": 0, "pdf_skipped": 0,
             "pdf_skipped_family": 0, "pdf_missing": 0,
             "md_copied": 0, "md_skipped": 0, "md_skipped_family": 0,
             "no_pdf_papers": [], "errors": []}
    for p in papers:
        try:
            r = migrate_paper(cfg, db, p["id"])
            if r["pdf"] == "copied":
                stats["pdf_copied"] += 1
            elif r["pdf"] == "skipped_same":
                stats["pdf_skipped"] += 1
            elif r["pdf"] == "skipped_family":
                stats["pdf_skipped_family"] += 1
            elif r["pdf"] in (None, "source_missing"):
                stats["pdf_missing"] += 1
                stats["no_pdf_papers"].append(
                    {"id": p["id"], "title": (p["title"] or p["folder"])[:60]})
            if r["md"] == "copied":
                stats["md_copied"] += 1
            elif r["md"] == "skipped_same":
                stats["md_skipped"] += 1
            elif r["md"] == "skipped_family":
                stats["md_skipped_family"] += 1
        except Exception as e:
            stats["errors"].append({"paper_id": p["id"],
                                    "detail": str(e)[:200]})
    db.create_job("library_migrate", None, "done",
                  f"total={stats['total']} pdf={stats['pdf_copied']}/"
                  f"{stats['pdf_skipped']}s md={stats['md_copied']}/"
                  f"{stats['md_skipped']}s err={len(stats['errors'])}")
    return stats


def purge_managed(cfg: Config, db: Database, paper_id: int) -> dict:
    """Delete managed copies (title-named pdf + md)."""
    if db.is_v2:
        from .asset_store import AssetStore
        from . import indexing, pathnorm

        store = AssetStore(cfg, db)
        managed_roots = [library_root(cfg), mineru_root(cfg)]
        asset_ids: set[str] = set()
        for r in db._conn.execute(
                "SELECT asset_id FROM paper_assets WHERE paper_id=?", (paper_id,)):
            asset_ids.add(str(r["asset_id"]))
        # include components of those assets (e.g. MD child images), recursively
        changed = True
        while changed:
            changed = False
            for aid in list(asset_ids):
                for r in db._conn.execute(
                        "SELECT child_asset_id FROM asset_components "
                        "WHERE parent_asset_id=?", (aid,)):
                    child = str(r["child_asset_id"])
                    if child not in asset_ids:
                        asset_ids.add(child)
                        changed = True

        # Resolve a deletable managed path for each candidate first.
        path_by_aid: dict[str, Path] = {}
        rows_by_aid: dict[str, dict] = {}
        for aid in sorted(asset_ids):
            row = db._conn.execute("SELECT * FROM assets WHERE asset_id=?",
                                   (aid,)).fetchone()
            if not row:
                continue
            row_d = dict(row)
            p = store.resolve_asset_path(row_d, mapped=False)
            if not p:
                continue
            inside = None
            for root in managed_roots:
                try:
                    pathnorm.ensure_within(root, p)
                    inside = root
                    break
                except pathnorm.PathValidationError:
                    continue
            if inside is None:
                continue  # originals/external sources are never touched
            path_by_aid[aid] = p
            rows_by_aid[aid] = row_d

        deletable: set[str] = set(path_by_aid)
        protected: set[str] = set()
        # 1) never delete an asset still referenced by another paper/link
        for aid in list(deletable):
            try:
                refs = db._conn.execute(
                    "SELECT COUNT(*) FROM paper_assets WHERE asset_id=? AND paper_id<>?",
                    (aid, paper_id)).fetchone()[0]
            except Exception:
                refs = 1
            if refs:
                protected.add(aid)
                deletable.discard(aid)
        # 2) a child asset (e.g. MD image) must survive whenever any parent
        # asset survives (shared MD asset, parent outside candidates, or a
        # parent whose file could not be purged).  Propagate until stable.
        changed = True
        while changed:
            changed = False
            for aid in sorted(list(deletable)):
                parents = [str(r[0]) for r in db._conn.execute(
                    "SELECT DISTINCT parent_asset_id FROM asset_components "
                    "WHERE child_asset_id=?", (aid,))]
                if any(par not in deletable for par in parents):
                    protected.add(aid)
                    deletable.discard(aid)
                    changed = True

        removed = 0
        removed_assets: list[str] = []
        removed_md_assets: list[str] = []
        # Delete parents before children; if a parent cannot be removed, keep
        # its children on disk instead of orphaning them.
        pending = set(deletable)
        while pending:
            progressed = False
            for aid in sorted(pending):
                parents = [str(r[0]) for r in db._conn.execute(
                    "SELECT DISTINCT parent_asset_id FROM asset_components "
                    "WHERE child_asset_id=?", (aid,))]
                if any(par in deletable and par not in removed_assets
                       for par in parents):
                    continue  # wait for / follow its parent
                pending.discard(aid)
                try:
                    pathnorm.maybe_long_path(path_by_aid[aid]).unlink()
                except OSError:
                    continue  # parent failure keeps children pending/skipped
                removed += 1
                removed_assets.append(aid)
                if rows_by_aid[aid].get("kind") == "md":
                    removed_md_assets.append(aid)
                progressed = True
            if not progressed:
                break

        from .db import now as _now
        with db.tx() as c:
            ts = _now()
            for aid in removed_assets:
                c.execute("UPDATE assets SET status='missing', updated_at=? "
                          "WHERE asset_id=?", (ts, aid))
                indexing.set_asset_index_state_in_tx(
                    c, aid, state="missing", indexed_sha256=None,
                    error="managed copy purged", ts=ts)
            # legacy view compatibility: old purge cleared files.managed
            c.execute("UPDATE files_legacy SET managed=0 WHERE paper_id=?",
                      (paper_id,))
        # Rebuild derived paper index state through the asset fan-out (all
        # linked search-enabled papers, each in its own transaction).  The
        # old FTS body is preserved and body_status becomes stale/error.
        for aid in removed_md_assets:
            try:
                db.rebuild_papers_for_asset(aid, cfg=cfg, root=cfg.root)
            except Exception:
                pass
        return {"paper_id": paper_id, "files_removed": removed,
                "assets_missing": sorted(removed_assets),
                "assets_protected": sorted(protected)}
    removed = 0
    for path in (_managed_pdf_path(cfg, db, paper_id),
                 _managed_md_path(cfg, db, paper_id)):
        if path and path.is_file():
            refs = db._conn.execute(
                "SELECT COUNT(*) FROM files WHERE kind=? AND managed_name=? AND paper_id<>?",
                ("pdf" if path.suffix.lower()==".pdf" else "md", path.name, paper_id)).fetchone()[0]
            if refs:
                continue
            try:
                path.unlink()
                removed += 1
            except OSError:
                pass
    with db.tx() as c:
        c.execute("UPDATE files SET managed=0 WHERE paper_id=?", (paper_id,))
    return {"paper_id": paper_id, "files_removed": removed}


# ---------------- phase-8: title-named landing for NEW files ----------------

def title_stem(db: Database, paper_id: int) -> str:
    """Sanitized title stem used for naming this paper's files."""
    title, fallback = _paper_title(db, paper_id)
    return _sanitize_filename(title, fallback)


def land_pdf(cfg: Config, db: Database, paper_id: int, src: Path) -> Path:
    """Move a freshly downloaded/uploaded PDF to data/library/{title}.pdf.

    This is the file's PRIMARY location (the row in `files` points here),
    not a mirror — phase-8 rule: every pdf ends up title-named."""
    if db.is_v2:
        from .asset_store import AssetStore, state_aware_call
        sha = sha256_of(Path(src))
        store = AssetStore(cfg, db)
        base_key = f"compat-land:{paper_id}:{sha}"
        res = state_aware_call(
            db, paper_id, "pdf", base_key,
            lambda ik: store.redownload(
                paper_id=paper_id, source_path=Path(src),
                filename=Path(src).name, source_ref="compat-land",
                idempotency_key=ik, caller_id="managed_v2-compat"))
        return Path(str(res.get("origin_path") or res.get("path")))
    d = library_root(cfg)
    d.mkdir(parents=True, exist_ok=True)
    filename = title_stem(db, paper_id) + ".pdf"
    dst = _safe_path(d, filename)
    if dst.is_file():
        if src.exists() and src.samefile(dst):
            return dst    # already at the right place (re-land, no-op)
        try:
            if sha256_of(src) == sha256_of(dst):
                src.unlink(missing_ok=True)
                return dst
        except OSError:
            pass
        dst = _unique_name(dst.parent, dst.stem, dst.suffix)
    try:
        shutil.move(str(src), str(dst))
    except OSError as e:
        # same-volume rename can fail on transient locks (AV scan, open
        # handle, SMB oplock). Fall back to copy+delete; keep the source
        # file when even that fails, so a downloaded pdf is never LOST.
        try:
            shutil.copy2(str(src), str(dst))
            src.unlink(missing_ok=True)
        except OSError as e2:
            raise RuntimeError(
                f"land_pdf: move failed ({e}); copy fallback failed ({e2}); "
                f"source kept at {src}") from e2
    return dst


def land_mineru_artifacts(cfg: Config, db: Database, paper_id: int,
                          src_md: Path, images: list[Path]) -> dict:
    """Land MinerU output as data/mineru/{title}.md (+ sibling image dir).

    The zip stays where it was (intermediate product, never indexed).
    Returns {md_path, image_dir, images: n}.
    The global lock serialises concurrent batches landing papers with the
    SAME title (duplicate papers) - without it, two workers race on
    {title}.md / {title}_images/ and one dies with WinError 2."""
    if db.is_v2:
        from .asset_store import AssetStore, state_aware_call
        from .db import now as _now
        src_md = Path(src_md)
        md_text = src_md.read_text(encoding="utf-8", errors="replace")
        imgs = {}
        for img in images or []:
            p = Path(img)
            if p.is_file():
                imgs[f"images/{p.name}"] = p
        md_sha = sha256_of(src_md)
        img_sig = hashlib.sha256("\n".join(
            f"{rel}:{sha256_of(p)}" for rel, p in sorted(imgs.items())
        ).encode("utf-8")).hexdigest()
        store = AssetStore(cfg, db)
        base_key = f"compat-mineru:{paper_id}:{md_sha}:{img_sig}"
        res = state_aware_call(
            db, paper_id, "md", base_key,
            lambda ik: store.md_reconvert(
                paper_id=paper_id, md_text=md_text, images=imgs,
                source="mineru", idempotency_key=ik,
                caller_id="managed_v2-compat"))
        md_path = Path(str(res.get("origin_path") or res.get("path")))
        if len(str(md_path)) > _LONG_THRESHOLD:
            md_path = Path(_to_long_path(str(md_path)))
        img_dir = None
        if res.get("images"):
            img_dir = mineru_root(cfg) / f"{res['md_asset_id']}_images"
            if len(str(img_dir)) > _LONG_THRESHOLD:
                img_dir = Path(_to_long_path(str(img_dir)))
        return {"md_path": md_path, "image_dir": img_dir,
                "images": int(res.get("images") or 0),
                "asset_id": res.get("md_asset_id"),
                "link_id": res.get("link_id"),
                "components": res.get("components") or []}
    with _LAND_LOCK:
        return _land_mineru_artifacts_locked(cfg, db, paper_id, src_md, images)


def _land_mineru_artifacts_locked(cfg: Config, db: Database, paper_id: int,
                                  src_md: Path, images: list[Path]) -> dict:
    d = mineru_root(cfg)
    d.mkdir(parents=True, exist_ok=True)
    stem = title_stem(db, paper_id)
    md_dst = _safe_path(d, stem + ".md")
    if md_dst.is_file():
        try:
            if sha256_of(src_md) == sha256_of(md_dst):
                pass    # identical content: keep the plain name (idempotent
                        # re-conversion must not pile up -2/-3 variants)
            else:
                md_dst = _unique_name(md_dst.parent, md_dst.stem, md_dst.suffix)
        except OSError:
            md_dst = _unique_name(md_dst.parent, md_dst.stem, md_dst.suffix)
    shutil.copyfile(str(src_md), str(md_dst))
    # the image dir must go through _safe_path too: building it off the plain
    # root put "{title}_images" (7 chars longer than the md) past the mkdir
    # limit for long titles, while the .md itself was already long-pathed
    img_dir = _safe_path(d, f"{md_dst.stem}_images")
    n = 0
    if images:
        img_dir.mkdir(parents=True, exist_ok=True)
        for img in images:
            if not img.is_file():
                continue   # source vanished - skip, do not fail the batch
            dst = _safe_path(img_dir, img.name)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(img), str(dst))
            n += 1
    return {"md_path": md_dst, "image_dir": img_dir if n else None, "images": n}


def verify_library(cfg: Config, db: Database) -> dict:
    """Consistency check: every paper with pdf/md must have its title-named
    copy on disk (or its original source path still resolvable).

    Schema v2 runs the full read-only check (all assets incl. images,
    existence/size/sha256, asset_index_state, FTS reconciliation, orphan
    references, legacy view mapping) and keeps the legacy summary keys.
    """
    papers = db.list_papers(sort="id")
    if db.is_v2:
        from . import maintenance
        with db._lock:
            rep = maintenance.verify_library_connection(
                db._conn, root=cfg.root, cfg=cfg, mode="full")
        stats = {
            "papers": len(papers),
            "missing_pdf": rep.get("missing_pdf", 0),
            "missing_md": rep.get("missing_md", 0),
            "missing_assets": rep.get("missing_assets", 0),
            "missing_images": rep.get("missing_images", 0),
            "missing_pdf_ids": rep.get("missing_pdf_ids", []),
            "missing_md_ids": rep.get("missing_md_ids", []),
            "missing_asset_ids": rep.get("missing_asset_ids", [])[:50],
            "missing_image_ids": rep.get("missing_image_ids", [])[:50],
            "ok": bool(rep.get("ok")),
            "errors": rep.get("errors", [])[:50],
            "error_count": len(rep.get("errors", [])),
            "warnings": rep.get("warnings", [])[:50],
            "warning_count": len(rep.get("warnings", [])),
            "index_counts": rep.get("index_counts", {}),
            "fts_errors": rep.get("fts_errors", 0),
            "legacy": rep.get("legacy", {}),
            "schema_version": rep.get("schema_version"),
        }
        db.create_job(
            "library_verify", None, "done",
            f"papers={stats['papers']} missing_pdf={stats['missing_pdf']} "
            f"missing_md={stats['missing_md']} "
            f"missing_assets={stats['missing_assets']} "
            f"missing_images={stats['missing_images']} "
            f"errors={stats['error_count']}")
        return stats
    missing_pdf, missing_md = [], []
    for p in papers:
        pf = db.get_file(p["id"], "pdf")
        if pf:
            mp = _managed_pdf_path(cfg, db, p["id"])
            src = _resolve_src(cfg, pf["path"])
            if not (mp and mp.is_file()) and not src:
                missing_pdf.append(p["id"])
        mf = db.get_file(p["id"], "md")
        if mf:
            mm = _managed_md_path(cfg, db, p["id"])
            src = _resolve_src(cfg, mf["path"])
            if not (mm and mm.is_file()) and not src:
                missing_md.append(p["id"])
    stats = {"papers": len(papers), "missing_pdf": len(missing_pdf),
             "missing_md": len(missing_md),
             "missing_pdf_ids": missing_pdf[:50],
             "missing_md_ids": missing_md[:50]}
    db.create_job("library_verify", None, "done",
                  f"papers={stats['papers']} missing_pdf={stats['missing_pdf']} "
                  f"missing_md={stats['missing_md']}")
    return stats
