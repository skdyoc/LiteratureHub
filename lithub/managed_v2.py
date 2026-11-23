"""Phase-7b managed library v2: title-named PDFs/MDs, long paths, idempotent.

Key change from v1: PDFs go to data/library/{title}.pdf (flat),
MDs go to data/mineru/{title}.md. Title-based naming throughout.
"""
from __future__ import annotations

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
    if path_str.startswith(_LP_PREFIX) or path_str.startswith(_UNC_LP_PREFIX):
        return path_str
    if path_str.startswith("\\\\"):
        return _UNC_LP_PREFIX + path_str[2:]
    return _LP_PREFIX + path_str


def _sanitize_filename(title: str, fallback: str) -> str:
    t = (title or "").strip() or (fallback or "").strip() or "untitled"
    t = re.sub(r'[<>:"/\\|?*]', "_", t)
    t = t.strip(" .")
    t = re.sub(r"[_\s]{2,}", "_", t)
    return t[:_MAX_FILENAME] or "untitled"


def _unique_name(directory: Path, base: str, ext: str) -> Path:
    candidate = directory / (base + ext)
    n = 2
    while candidate.exists():
        candidate = directory / (f"{base}-{n}{ext}")
        n += 1
    return candidate


def _safe_path(directory: Path, filename: str) -> Path:
    full = str(directory / filename)
    if len(full) > _LONG_THRESHOLD:
        lp = _to_long_path(full)
        lp_cmp = lp
        if lp.lower().startswith(_UNC_LP_PREFIX.lower()):
            lp_cmp = "\\\\" + lp[len(_UNC_LP_PREFIX):]
        elif lp.lower().startswith(_LP_PREFIX.lower()):
            lp_cmp = lp[len(_LP_PREFIX):]
        dir_canon = _root_canonical(directory)
        if not lp_cmp.lower().startswith(dir_canon.lower()):
            raise ValueError(f"path escapes root: {filename}")
        return Path(lp)
    p = directory / filename
    try:
        resolved = p.resolve()
    except OSError:
        # resolve() can fail on transient SMB states; the filename is
        # sanitized already, so the joined path is safe to use
        return p
    if not resolved.is_relative_to(directory.resolve()):
        raise ValueError(f"path escapes root: {filename}")
    return resolved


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


def _managed_pdf_path(cfg: Config, db: Database, paper_id: int) -> Path | None:
    if not db.get_file(paper_id, "pdf"):
        return None
    title, fallback = _paper_title(db, paper_id)
    filename = _sanitize_filename(title, fallback) + ".pdf"
    d = library_root(cfg)
    d.mkdir(parents=True, exist_ok=True)
    return _safe_path(d, filename)


def _managed_md_path(cfg: Config, db: Database, paper_id: int) -> Path | None:
    if not db.get_file(paper_id, "md"):
        return None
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
    """Copy PDF→data/library/{title}.pdf, MD→data/mineru/{title}.md.
    Pure disk operation: NO file-row changes (managed copies are mirrors,
    not separate DB entities — _resolve_file checks managed path first).

    One managed copy per title family: duplicate paper rows sharing a
    (sanitized) title — multi-version imports pending phase-2 merge — do
    NOT each get a -N variant. The first row lands under the plain name;
    siblings are skipped (skipped_family). Their originals stay in the
    read-only tree; version_conflicts keeps working off the source rows."""
    result = {"paper_id": paper_id, "pdf": None, "md": None}

    # PDF
    pf = db.get_file(paper_id, "pdf")
    if pf:
        src = _resolve_src(cfg, pf["path"])
        if src:
            d = library_root(cfg)
            d.mkdir(parents=True, exist_ok=True)
            stem = title_stem(db, paper_id)
            if _family_sha_hit(d, stem, ".pdf", pf["sha256"]):
                result["pdf"] = "skipped_same"
            elif _family_exists(d, stem, ".pdf"):
                result["pdf"] = "skipped_family"
            else:
                dst = _safe_path(d, stem + ".pdf")
                shutil.copyfile(str(src), str(dst))
                result["pdf"] = "copied"
        else:
            result["pdf"] = "source_missing"

    # MD
    mf = db.get_file(paper_id, "md")
    if mf:
        src = _resolve_src(cfg, mf["path"])
        if src:
            d = mineru_root(cfg)
            d.mkdir(parents=True, exist_ok=True)
            stem = title_stem(db, paper_id)
            if _family_sha_hit(d, stem, ".md", mf["sha256"]):
                result["md"] = "skipped_same"
            elif _family_exists(d, stem, ".md"):
                result["md"] = "skipped_family"
            else:
                dst = _safe_path(d, stem + ".md")
                shutil.copyfile(str(src), str(dst))
                result["md"] = "copied"
        else:
            result["md"] = "source_missing"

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
    removed = 0
    for path in (_managed_pdf_path(cfg, db, paper_id),
                 _managed_md_path(cfg, db, paper_id)):
        if path and path.is_file():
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
    copy on disk (or its original source path still resolvable)."""
    papers = db.list_papers(sort="id")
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
