"""Phase-1 tree scanner: unified candidate model for heterogeneous trees.

Handles the layouts observed in real-world literature trees:
  A. paper dirs        : dir with full.md (+ images/jsons/[*_origin.pdf])
  B. md trees          : md/<pdf-stem>/<inner>/full.md  (walk up for a usable key)
  C. mineru uuid dirs  : <title>.pdf-<uuid>/full.md + *_origin.pdf + images
  D. flat pdf dirs     : YYYY_Title.pdf / NN_Author_YYYY_Title.pdf /
                         Chinese_Title_Author[_caj2pdf].pdf

Non-destructive by construction: only stat/read operations.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

EXCLUDE_DIRS = {"node_modules", "caj2pdf", "__pycache__", ".pytest_cache"}

_LP_PREFIX = "\\\\?\\"


def longpath(p: Path | str) -> Path:
    """Return a \\\\?\\-prefixed path for Windows (bypasses MAX_PATH).

    UNC paths use ``\\\\?\\UNC\\server\\share`` (naively prepending ``\\\\?\\``
    to ``\\\\server\\share`` is invalid)."""
    from . import pathnorm
    s = str(p)
    if os.name == "nt":
        return Path(pathnorm.add_long_prefix(s))
    return Path(s)


def storage_path(p: Path | str) -> Path:
    """Strip the \\\\?\\ prefix when the plain path is safely under MAX_PATH,
    so ordinary rows keep clean paths; keep the prefix only for long paths."""
    s = str(p)
    if s.startswith("\\\\?\\") and len(s) - 4 < 240:
        return Path(strip_long_path(s))
    return Path(s)


def strip_long_path(s: str) -> str:
    from . import pathnorm
    return pathnorm.strip_long_prefix(s)

_UUID_SUFFIX = re.compile(r"-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                          r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_YEAR = re.compile(r"(19|20)\d{2}")


def _excluded(name: str) -> bool:
    return name.startswith(".") or name in EXCLUDE_DIRS


def norm_key(s: str) -> str:
    """Normalization for linkage: lowercase, alnum+CJK only."""
    return "".join(ch for ch in s.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def strip_machine_suffix(name: str) -> str:
    """`title.pdf-<uuid>` / `title-<uuid>` -> `title`."""
    name = _UUID_SUFFIX.sub("", name)
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    return name


@dataclass
class MdGroup:
    key_dir: Path          # outermost dir that exclusively belongs to this group
    files_root: Path       # dir that directly contains full.md / paper.pdf
    full_md: Path | None   # full.md inside files_root, if present
    rel_key: str           # POSIX relpath of key_dir from scan root


@dataclass
class PdfCand:
    path: Path
    rel: str               # POSIX relpath from scan root
    stem_norm: str
    stem: str


@dataclass
class PaperPlan:
    key: str               # folder key (POSIX relpath, pdf-preferred)
    pdf: PdfCand | None = None
    group: MdGroup | None = None
    match: dict = field(default_factory=dict)  # {method, score} when merged


def walk_candidates(root: Path) -> tuple[list[MdGroup], list[PdfCand], dict]:
    """One read-only walk collecting paper groups and loose pdf candidates.

    A GROUP is a directory that directly contains full.md (MinerU output,
    pilot format) or paper.pdf (pilot format without conversion); the whole
    subtree belongs to that one paper. Loose *.pdf files in any other
    directory become individual pdf candidates (flat collections).
    """
    groups: list[MdGroup] = []
    pdfs: list[PdfCand] = []
    stats = {"dirs": 0, "excluded_dirs": 0, "loose_md_skipped": 0}

    # walk with a \\?\-prefixed root: os.walk SILENTLY skips directories whose
    # absolute path exceeds MAX_PATH (found on the real tree: 42 pdfs under
    # 265-363 char double-nested conversion dirs were missed that way)
    lp_root = longpath(root)
    for dirpath, dirnames, filenames in os.walk(str(lp_root)):
        kept = [d for d in dirnames if not _excluded(d)]
        stats["excluded_dirs"] += len(dirnames) - len(kept)
        dirnames[:] = kept
        here = Path(dirpath)
        stats["dirs"] += 1

        if "full.md" in filenames or "paper.pdf" in filenames:
            # self-contained paper dir: whole subtree belongs to this group
            key_dir = _outermost_exclusive(here, lp_root)
            groups.append(MdGroup(
                key_dir=key_dir, files_root=here,
                full_md=here / "full.md" if "full.md" in filenames else None,
                rel_key=PurePosixPath(
                    key_dir.relative_to(lp_root).as_posix()).as_posix()))
            dirnames[:] = []  # do not emit candidates from inside the group
            continue

        # loose md files (not full.md) are notes/reports, not papers
        stats["loose_md_skipped"] += sum(
            1 for f in filenames if f.lower().endswith(".md"))
        for f in filenames:
            if f.lower().endswith(".pdf"):
                p = here / f
                stem = p.stem
                pdfs.append(PdfCand(path=p,
                                    rel=p.relative_to(lp_root).as_posix(),
                                    stem_norm=norm_key(strip_machine_suffix(stem)),
                                    stem=stem))
    return groups, pdfs, stats


def _iter_all_files(d: Path):
    for dirpath, _dirs, files in os.walk(d):
        for f in files:
            yield Path(dirpath) / f


# machine-generated dir names: `2026_10.1088_...` (year+doi) or uuid-leading
_MACHINE_NAME = re.compile(r"^\d{4}_10\.|^[0-9a-f]{8}-[0-9a-f]{4}-", re.I)


def _outermost_exclusive(here: Path, root: Path) -> Path:
    """md/<stem>/<machine-named-inner>/full.md -> key on <stem>.

    Walk up while the CURRENT dir name looks machine-generated (year_doi or
    uuid prefix); stop at the first human-meaningful name regardless of how
    many siblings the parent has.
    """
    cur = here
    while cur != root and _MACHINE_NAME.match(cur.name):
        cur = cur.parent
    return cur


# ---------------- name parsing (4 observed filename styles) ----------------

@dataclass
class ParsedName:
    title: str | None = None
    year: int | None = None
    authors: list[str] = field(default_factory=list)
    confidence: float = 0.0
    style: str = "unknown"


_CJK = re.compile(r"[\u4e00-\u9fff]")


def parse_name(stem: str) -> ParsedName:
    s = strip_machine_suffix(stem).strip()
    # style 1: YYYY_Title
    m = re.match(r"^(\d{4})_(.+)$", s)
    if m and _YEAR.fullmatch(m.group(1)):
        return ParsedName(title=m.group(2).replace("_", " ").strip(),
                          year=int(m.group(1)), confidence=0.55, style="year_title")
    # style 2: NN[_b]_Author_YYYY[_YYYY]_Title  (PPT引用文献)
    m = re.match(r"^\d{1,2}[a-z]?(?:_|$)", s)
    if m:
        rest = re.sub(r"^\d{1,2}[a-z]?_", "", s)
        years = re.findall(r"(?<=_)(19|20)\d{2}(?=_)|^(19|20)\d{2}_", rest)
        ym = re.search(r"_(19|20)\d{2}_(?=.*_)", rest)
        if ym:
            year = int(ym.group(0).strip("_"))
            before = rest[:ym.start()]
            after = rest[ym.end():].strip("_")
            # sometimes the year repeats right after (2018_2018_Title)
            after = re.sub(r"^(19|20)\d{2}_", "", after)
            author = before.split("_")[-1] if before else ""
            authors = [author] if 0 < len(author) <= 20 and not _CJK.search(author) else []
            return ParsedName(title=after.replace("_", " ").strip() or None,
                              year=year, authors=authors,
                              confidence=0.5 if after else 0.3, style="seq_author_year")
        return ParsedName(title=rest.replace("_", " ").strip() or None,
                          confidence=0.3, style="seq_fallback")
    # style 3: Chinese_Title_Author[_caj2pdf]
    if _CJK.search(s):
        core = re.sub(r"_caj2pdf$", "", s)
        parts = core.split("_")
        tail = parts[-1] if len(parts) > 1 else ""
        if tail and 2 <= len(tail) <= 4 and _CJK.search(tail):
            title = "_".join(parts[:-1])
            return ParsedName(title=title, authors=[tail],
                              confidence=0.45, style="chinese_author")
        return ParsedName(title=core, confidence=0.4, style="chinese_plain")
    # fallback
    return ParsedName(title=s.replace("_", " ").strip() or None,
                      confidence=0.3, style="plain")


# ---------------- linkage: pdf candidates <-> md groups ---------------------

def _token_overlap(a: str, b: str) -> float:
    ta = {w for w in re.split(r"\W+", (a or "").lower()) if len(w) > 2}
    tb = {w for w in re.split(r"\W+", (b or "").lower()) if len(w) > 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta | tb), 1)


def link(pdfs: list[PdfCand], groups: list[MdGroup]) -> list[PaperPlan]:
    """Merge pdf candidates and md-bearing groups into paper plans.

    Groups that already contain their own pdf (pilot/mineru format) are
    standalone. Remaining pdf candidates are linked to groups that have a
    full.md: exact normalized-key equality first, then token overlap >= 0.8.
    Match evidence is recorded on the plan.
    """
    plans: list[PaperPlan] = []
    used: set[int] = set()

    selfcontained = [i for i, g in enumerate(groups) if g.full_md]
    by_norm: dict[str, int] = {}
    for i in selfcontained:
        k = norm_key(strip_machine_suffix(groups[i].key_dir.name))
        if k:
            by_norm.setdefault(k, i)

    for pdf in pdfs:
        plan = PaperPlan(key=str(Path(pdf.rel).with_suffix("")).replace("\\", "/"))
        plan.pdf = pdf
        idx = by_norm.get(pdf.stem_norm)
        method, score = None, 0.0
        if idx is not None and idx not in used:
            method, score = "stem-equality", 1.0
        else:
            best_i, best_s = None, 0.0
            for i in selfcontained:
                if i in used:
                    continue
                s = _token_overlap(strip_machine_suffix(groups[i].key_dir.name),
                                   pdf.stem)
                if s > best_s:
                    best_i, best_s = i, s
            if best_i is not None and best_s >= 0.8:
                idx, method, score = best_i, "token-overlap", round(best_s, 3)
        if idx is not None and method:
            plan.group = groups[idx]
            used.add(idx)
            plan.match = {"method": method, "score": score}
        plans.append(plan)

    for i, g in enumerate(groups):
        if i not in used:
            plans.append(PaperPlan(key=g.rel_key, group=g))
    return plans
