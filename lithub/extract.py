"""Metadata extraction from local artifacts only (filename + MinerU markdown).

Every candidate carries (source, confidence). Sources here are:
- filename : year+title from the `YYYY_Title_with_underscores` convention (0.55)
- markdown : heuristics over the converted full.md (0.65-0.75)
Remote enrichment (crossref/openalex) happens in the importer with higher
confidence; manual edits always win (1.0).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

# Headings that are publisher boilerplate, never a paper title.
_BOILERPLATE_HEADINGS = {
    "articles you may be interested in", "aip advances", "view online",
    "export citation", "check for updates", "learn more", "contents",
}

_DOI_RE = re.compile(
    r"(?:https?://(?:dx\.)?doi\.org/|doi\s*[:=]\s*)(10\.\d{4,9}/[^\s\"'<>\]\),;]+)",
    re.IGNORECASE,
)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")


@dataclass
class Candidates:
    title: list[tuple[str, float]] = field(default_factory=list)
    authors: list[tuple[str, float]] = field(default_factory=list)
    year: list[tuple[int, float]] = field(default_factory=list)
    doi: list[tuple[str, float]] = field(default_factory=list)
    journal: list[tuple[str, float]] = field(default_factory=list)
    abstract: list[tuple[str, float]] = field(default_factory=list)


def from_filename(source_name: str, c: Candidates | None = None) -> Candidates:
    """Parse `2023_Thermal_performance_...` style names."""
    c = c or Candidates()
    name = source_name.strip()
    m = re.match(r"^(\d{4})_(.+)$", name)
    if m:
        c.year.append((int(m.group(1)), 0.55))
        title = m.group(2).replace("_", " ").strip()
        c.title.append((title, 0.55))
    else:
        c.title.append((name.replace("_", " ").strip(), 0.35))
    return c


def _clean_authors_line(line: str) -> list[str]:
    line = re.sub(r"\(([^()]*)\)", "", line)  # drop CJK annotations: Rivera (王晓明)
    parts = re.split(r"[;]|(?:,\s+and\s+)|(?:\s+and\s+)|,", line)
    names = []
    for p in parts:
        p = re.sub(r"\d|\*|†|‡|§|¶|#", "", p).strip(" ,.-–")
        # a person name: 2-5 words, mostly letters, no URLs/emails
        if not p or "@" in p or len(p) < 4 or len(p.split()) > 6:
            continue
        if re.search(r"https?|university|institute|department|correspond", p, re.I):
            continue
        if not re.match(r"^[A-Za-zÀ-ž'\-. ]+$", p):
            continue
        names.append(p)
    return names


def _token_overlap(a: str, b: str) -> float:
    ta = {w for w in re.split(r"\W+", (a or "").lower()) if len(w) > 2}
    tb = {w for w in re.split(r"\W+", (b or "").lower()) if len(w) > 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta | tb), 1)


def from_markdown(text: str, c: Candidates | None = None,
                  hint_title: str | None = None) -> Candidates:
    """Heuristics that handle at least the layouts present in the pilot set:
    AIP style  : `# Title` heading, authors line with `;`, `# ABSTRACT` section.
    Copernicus : `# Title`, author line with commas, inline `Abstract. ...`.
    TCSME style: journal name as first H1, real title as a later H1.
    When `hint_title` (e.g. from the filename) is given, the H1 most similar
    to it wins over the first H1 - this avoids picking journal boilerplate.
    """
    c = c or Candidates()
    lines = text.splitlines()
    head = "\n".join(lines[:400])

    # ---- title: non-boilerplate H1s, ranked against the filename hint
    h1s = [ln[2:].strip() for ln in lines[:60]
           if ln.startswith("# ") and ln[2:].strip()
           and ln[2:].strip().lower().strip(" .") not in _BOILERPLATE_HEADINGS]
    if h1s:
        if hint_title:
            best_h1 = max(h1s, key=lambda t: (_token_overlap(t, hint_title), -h1s.index(t)))
            c.title.append((best_h1, 0.75))
        else:
            c.title.append((h1s[0], 0.75))

    # ---- authors: first paragraph-ish line after the *chosen* title that looks like names
    title_idx = None
    if h1s:
        chosen = c.title[-1][0] if c.title else h1s[0]
        for i, ln in enumerate(lines[:60]):
            if ln.startswith("# ") and ln[2:].strip() == chosen:
                title_idx = i
                break
    if title_idx is not None:
        for ln in lines[title_idx + 1:title_idx + 8]:
            s = ln.strip()
            if not s or s.startswith(("#", "!", "[", "|", "<")):
                continue
            if re.search(r"university|institute|department|faculty|correspond", s, re.I):
                break
            names = _clean_authors_line(s)
            if len(names) >= 1 and sum(len(n) for n in names) / max(len(names), 1) > 6:
                c.authors.append((names, 0.65))
                break

    # ---- doi: first match in the document head
    m = _DOI_RE.search(head)
    if m:
        doi = m.group(1).rstrip(".,;")
        c.doi.append((doi, 0.9))

    # ---- year: from lines like `Physics of Fluids 35, 076120 (2023)` or `Received: ... 2025`
    for ln in lines[:120]:
        m = re.search(r"\((19|20)\d{2}\)", ln)
        if m and re.search(r"\d{2},\s*\d{4,6}|\bvol\b|received|published", ln, re.I):
            c.year.append((int(m.group(0)[1:-1]), 0.7))
            break

    # ---- journal: `Journal Name 12, 345678 (2023)` near (usually just above) a doi link
    for i, ln in enumerate(lines[:60]):
        if _DOI_RE.search(ln):
            for back in range(1, 5):  # nearest non-empty line above the doi
                if i - back < 0:
                    break
                prev = lines[i - back].strip()
                if not prev:
                    continue
                m = re.match(r"^([A-Z][A-Za-z&:\s\-']+?)\s+\d+,?\s+\d{4,7}\s*\(\d{4}\)$", prev)
                if m:
                    c.journal.append((m.group(1).strip(), 0.65))
                break
            break

    # ---- abstract: `# ABSTRACT` section or inline `Abstract.` paragraph
    abs_text = _abstract_after_heading(lines)
    conf = 0.75
    if abs_text is None:
        abs_text, conf = _inline_abstract(text), 0.7
    if abs_text:
        c.abstract.append((abs_text.strip(), conf))
    return c


def _abstract_after_heading(lines: list[str]) -> str | None:
    for i, ln in enumerate(lines):
        if re.match(r"^#{1,3}\s*(abstract|摘要)\s*$", ln.strip(), re.I):
            buf: list[str] = []
            for nxt in lines[i + 1:i + 30]:
                if nxt.startswith("#"):
                    break
                if re.match(r"^(published|received|accepted|doi\b|https?://)",
                            nxt.strip(), re.I):
                    break
                buf.append(nxt)
            text = "\n".join(buf).strip()
            if 80 < len(text) < 4000:
                return text
    return None


def _inline_abstract(text: str) -> str | None:
    m = re.search(r"(?:^|\n)(?:\*\*)?Abstract(?:\*\*)?\s*[.:]\s*(.+?)(?:\n#|\n\d\s+Introduction|\Z)",
                  text, re.S | re.I)
    if m:
        t = m.group(1).strip()
        return t if 80 < len(t) < 4000 else None
    return None


def best(c: Candidates) -> dict:
    """Collapse candidates into one value per field, keeping provenance."""
    def pick(pairs):
        return max(pairs, key=lambda x: x[1]) if pairs else (None, 0.0)

    title, t_conf = pick(c.title)
    authors, a_conf = pick(c.authors)
    year, y_conf = pick(c.year)
    doi, d_conf = pick(c.doi)
    journal, j_conf = pick(c.journal)
    abstract, abs_conf = pick(c.abstract)
    src = lambda conf, threshold=0.7: "markdown" if conf >= threshold else "filename"  # noqa: E731
    return {
        "title": (title, t_conf, src(t_conf)),
        "authors": (authors, a_conf, "markdown" if authors else "filename"),
        "year": (year, y_conf, src(y_conf)),
        "doi": (doi, d_conf, "markdown" if doi else "filename"),
        "journal": (journal, j_conf, "markdown" if journal else "filename"),
        "abstract": (abstract, abs_conf, "markdown" if abstract else "filename"),
    }


def extract_paper(source_name: str, md_text: str | None) -> dict:
    c = from_filename(source_name)
    hint = c.title[0][0] if c.title else None
    if md_text:
        from_markdown(md_text, c, hint_title=hint)
    return best(c)


def read_source_name(folder: Path) -> str:
    sn = folder / "source_name.txt"
    if sn.is_file():
        return sn.read_text(encoding="utf-8", errors="replace").strip()
    return folder.name
