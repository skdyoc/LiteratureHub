"""Phase-6: kind classification + smart title recognition + MD verification.

kind: article | thesis | conference | other  (papers.kind, provenance-managed)

Classification heuristics (recorded with source=heuristic, conf 0.5-0.7):
- thesis:    filename/md contains 硕士|博士|学位论文, or journal field says it
- conference: contains conference|proceedings|会议|摘要集
- other:     PPT-style/speech/report/data (slide structure, no abstract &
             no references), filename contains 汇报|讲稿|PPT|总结|调研|报告,
             or NO title extractable AND no doi
- article:   default
"""
from __future__ import annotations

import re

KINDS = ("article", "thesis", "conference", "other")

_CJK = re.compile(r"[\u4e00-\u9fff]")
_FILENAME_OTHER = re.compile(r"汇报|讲稿|PPT|总结|调研|报告|答辩|开题|slide|研制|示范|方案|可行性|项目申请|结题|验收",
                             re.I)
_MD_HAS_ABSTRACT = re.compile(r"(^|\n)#?\s*(abstract|摘\s*要)\b", re.I)
_MD_HAS_REFS = re.compile(r"(^|\n)#?\s*(references|参考文献|bibliography)\b",
                          re.I)
_MD_SLIDE_MARKERS = re.compile(
    r"(\n\s*\d{1,3}\s*\n|\n\s*[•\-–—]\s+|\f|\n\s*\*\s*\n)", re.I)


def classify_paper(filename: str, md_text: str | None, journal: str | None,
                   has_title: bool, has_doi: bool) -> tuple[str, float, list]:
    """Return (kind, confidence, evidence) using filename/md/journal clues."""
    evidence: list[str] = []
    blob = f"{filename}"
    j = (journal or "")

    if re.search(r"硕士|博士|学位论文", blob) or re.search(
            r"硕士|博士学位论文|学位论文", j):
        return "thesis", 0.7, ["文件名/期刊含学位论文特征"]
    if re.search(r"conference|proceedings|会议|摘要集|meeting|symposium", blob, re.I) or \
            re.search(r"conference|proceedings|会议", j, re.I):
        return "conference", 0.65, ["文件名/期刊含会议特征"]

    md = md_text or ""
    if _FILENAME_OTHER.search(blob):
        evidence.append(f"文件名含非文献关键词({_FILENAME_OTHER.search(blob).group(0)})")
    if md:
        if not _MD_HAS_ABSTRACT.search(md):
            evidence.append("MD 无摘要段")
        if not _MD_HAS_REFS.search(md):
            evidence.append("MD 无参考文献段")
        # slide-deck heuristic: many short lines / page breaks, few paragraphs
        paras = [p for p in re.split(r"\n\s*\n", md) if len(p.strip()) > 120]
        if len(paras) <= 1 and len(md) > 400:
            evidence.append("MD 呈幻灯片/短行结构(无长段落)")
    if re.search(r"\d+\.\d+$", blob.strip()):
        evidence.append("文件名以版本号结尾(非学术)")
    if evidence and (not has_title or not has_doi or
                     _FILENAME_OTHER.search(blob)):
        return "other", 0.55, evidence
    if not has_title and not has_doi:
        return "other", 0.5, ["无法提取标题且无 DOI"]
    return "article", 0.5, ["默认期刊论文"]


# ------------------ smart title recognition ----------------------------------

_BIBTEX_TAIL = re.compile(
    r"^(?P<author>[A-Z][A-Za-z'\- ]+?)\s+"
    r"(?P<year>19|20\d{2})\s+"
    r"(?P<journal>(?:[A-Z]\.?\s*)+(?:[A-Za-z\.]+\s*)*?)\s+"
    r"(?P<vol>\d{1,5})\s+(?P<article>\d{4,8})$")

_TRUNC_LEN = 240  # windows path budget


def detect_truncation(stem: str) -> bool:
    """Filename-level truncation: >=240 chars, or the known windows tail-cut
    shape (ends mid-word / no space before end after 200+ chars)."""
    if len(stem) >= _TRUNC_LEN:
        return True
    if len(stem) > 200 and not re.search(r"[\s_\-)]$", stem) and \
            not _CJK.search(stem[-1]):
        return True
    return False


def parse_bibtex_filename(stem: str) -> dict | None:
    """'De Silva 2022 J. Phys. Conf. Ser. 2265 042068' -> dict with
    author/year/journal/volume/article and title=None. Author is NEVER a
    title. Returns None when the pattern doesn't match."""
    m = _BIBTEX_TAIL.match(stem.strip())
    if not m:
        return None
    journal = re.sub(r"\s+", " ", m.group("journal")).strip()
    if len(journal) < 3:           # too thin to be a journal abbreviation
        return None
    return {"author": m.group("author").strip(),
            "year": int(m.group("year")),
            "journal": journal,
            "volume": m.group("vol"),
            "article": m.group("article"),
            "title": None}


def fuzzy_complete_title(db, connectors, fragment: str, extra: dict | None,
                         min_score: float = 0.55) -> tuple[str | None, dict]:
    """Search Crossref (then OpenAlex by DOI if one surfaces) with the best
    available fragment; accept the top candidate only if the normalized
    score >= min_score. Returns (title, {source, confidence, matched})."""
    extra = extra or {}
    queries = []
    if fragment and len(fragment) >= 12:
        queries.append(("crossref", fragment))
    if extra.get("doi"):
        return _via_openalex_doi(connectors, extra["doi"])
    if extra.get("author") and extra.get("year"):
        queries.append(("crossref",
                        (f'{extra["author"]} {extra["year"]} '
                         f'{extra.get("journal", "")}').strip()))
    import re as _re

    def toks(t):
        return {w for w in _re.split(r"\W+", (t or "").lower()) if len(w) > 2}

    best = (None, 0.0, None, None)
    for src, q in queries:
        try:
            if src == "crossref":
                cands = connectors.crossref.query_by_title(q)
            else:
                cands = connectors.openalex.search_by_title(q)
        except Exception:
            continue
        for c in cands:
            title = c.get("title") or ""
            # fragment may be empty (bibtex path): score against the query
            # terms + author/journal tokens instead
            ref = toks(fragment) or toks(q)
            score = _jaccard(ref, toks(title))
            # structural bonus: candidate carries matching year/volume
            if extra.get("year") and str(c.get("year")) == str(extra["year"]):
                score = min(1.0, score + 0.25)
            journal_hit = bool(
                extra.get("journal") and _journal_alias_match(
                    extra["journal"], c.get("journal") or ""))
            if journal_hit:
                score = min(1.0, score + 0.15)
            year_hit = bool(
                extra.get("year") and
                str(c.get("year")) == str(extra["year"]))
            author_hit = bool(
                extra.get("author") and
                extra["author"].split()[-1].lower() in
                " ".join(c.get("authors") or []).lower())
            # structural evidence ladder (BibTeX lookups carry no title
            # fragment to jaccard against): year+journal floor 0.60,
            # +author alignment floor 0.72
            if year_hit and journal_hit:
                score = max(score, 0.72 if author_hit else 0.60)
            if score > best[1]:
                best = (title, score, src, c)
    if best[0] and best[1] >= min_score:
        return best[0], {"source": best[2],
                         "confidence": round(0.5 + 0.45 * best[1], 3),
                         "matched": best[3]}
    return None, {"source": None, "confidence": 0.0}


def _journal_alias_match(abbr: str, full: str) -> bool:
    """'J. Phys. Conf. Ser.' vs 'Journal of Physics: Conference Series':
    compare normalized initials of alpha words (dots/spaces stripped)."""
    _stop = {"of", "the", "and", "in", "for", "on", "a", "an", "der",
             "die", "das", "la", "le", "de"}

    def initials(s):
        words = [w for w in re.split(r"[^A-Za-z]+", s)
                 if w and w.lower() not in _stop]
        return "".join(w[0].lower() for w in words)
    a, b = initials(abbr), initials(full)
    return bool(a) and a == b


def _via_openalex_doi(connectors, doi: str):
    try:
        cand = connectors.openalex.get_by_doi(doi)
    except Exception:
        return None, {"source": None, "confidence": 0.0}
    if cand and cand.get("title"):
        return cand["title"], {"source": "openalex", "confidence": 0.95,
                               "matched": cand}
    return None, {"source": None, "confidence": 0.0}


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / max(len(a | b), 1)


# ------------------ MD vs metadata verification ------------------------------

def verify_md_matches(md_text: str, title: str | None, doi: str | None,
                      first_author: str | None) -> dict:
    """Decide whether converted MD is the same work as the stored metadata.
    match=yes|no|uncertain with per-signal evidence (no mocking - pure text
    scoring; callers record the verdict)."""
    md = md_text or ""
    head = md[:8000]
    signals = {}

    if title:
        tt = [w for w in re.split(r"\W+", title.lower()) if len(w) > 3]
        # keep top-8 distinctive words
        tt = [w for w in tt if w not in
              ("with", "from", "that", "this", "using", "based", "study")][:8]
        hit = sum(1 for w in tt if w in md.lower())
        signals["title_words"] = {"hits": hit, "of": len(tt)}
    if doi and doi.lower() in md.lower():
        signals["doi_string"] = True
    if first_author:
        last = first_author.split()[-1].lower()
        if len(last) > 2 and last in md.lower():
            signals["first_author"] = True

    score = 0.0
    if "title_words" in signals and signals["title_words"]["of"]:
        ratio = signals["title_words"]["hits"] / signals["title_words"]["of"]
        score += 0.5 * min(ratio, 1.0)
    if signals.get("doi_string"):
        score += 0.35
    if signals.get("first_author"):
        score += 0.15

    verdict = "yes" if score >= 0.6 else ("no" if score < 0.3 else "uncertain")
    return {"match": verdict, "score": round(score, 3), "signals": signals}
