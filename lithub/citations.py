"""Citation export: BibTeX and GB/T 7714-2015.

Entry-type mapping (by journal field semantics):
  journal contains 博士/硕士(学位论文) -> @phdthesis / @mastersthesis, [D]
  journal contains 会议/proceedings/conference -> @inproceedings, [C]
  otherwise                                -> @article, [J]
"""
from __future__ import annotations

import re


def _classify(journal: str | None) -> str:
    j = (journal or "").lower()
    if "博士" in j or "博士" in (journal or ""):
        return "phdthesis"
    if "硕士" in (journal or ""):
        return "mastersthesis"
    if any(k in j for k in ("conference", "proceedings", "meeting", "symposium")) \
            or "会议" in (journal or ""):
        return "inproceedings"
    return "article"


def _bibtex_escape(s: str) -> str:
    return (s or "").replace("\\", "\\textbackslash{}") \
                   .replace("&", "\\&").replace("%", "\\%") \
                   .replace("$", "\\$").replace("#", "\\#") \
                   .replace("{", "\\{").replace("}", "\\}") \
                   .replace("~", "\\textasciitilde{}") \
                   .replace("^", "\\textasciicircum{}")


def _bibtex_key(paper: dict) -> str:
    first = ""
    if paper.get("authors"):
        first = re.sub(r"\W+", "", paper["authors"][0]).lower()[:12]
    year = paper.get("year") or "nd"
    word = re.sub(r"\W+", "", (paper.get("title") or "paper"))[:10].lower()
    return f"{first}{year}{word}"


def _bibtex_authors(authors: list[str]) -> str:
    out = []
    for a in authors:
        parts = a.split()
        if len(parts) >= 2:
            out.append(f"{parts[-1]}, {' '.join(parts[:-1])}")
        else:
            out.append(a)
    return " and ".join(out)


def to_bibtex(paper: dict) -> str:
    kind = _classify(paper.get("journal"))
    if kind == "phdthesis":
        entry, journal_field = "phdthesis", ("school", "")
    elif kind == "mastersthesis":
        entry, journal_field = "mastersthesis", ("school", "")
    elif kind == "inproceedings":
        entry, journal_field = "inproceedings", ("booktitle", paper.get("journal") or "")
    else:
        entry, journal_field = "article", ("journal", paper.get("journal") or "")

    fields: list[tuple[str, str]] = [
        ("author", _bibtex_authors(paper.get("authors") or [])),
        ("title", paper.get("title") or ""),
        journal_field,
        ("year", str(paper.get("year") or "")),
    ]
    if paper.get("volume"):
        fields.append(("volume", str(paper["volume"])))
    if paper.get("issue"):
        fields.append(("number", str(paper["issue"])))
    if paper.get("pages"):
        fields.append(("pages", str(paper["pages"]).replace("-", "--")))
    if paper.get("doi"):
        fields.append(("doi", paper["doi"]))
    if kind in ("phdthesis", "mastersthesis"):
        fields.append(("type", paper.get("journal") or ""))  # 硕士/博士学位论文
    lines = [f"@{entry}{{{_bibtex_key(paper)},"]
    for name, value in fields:
        if value in (None, ""):
            continue
        lines.append(f"  {name} = {{{_bibtex_escape(str(value))}}},")
    lines.append("}")
    return "\n".join(lines)


def _gbt_authors(authors: list[str], lang_zh: bool) -> str:
    if not authors:
        return "佚名" if lang_zh else "Anon"
    if len(authors) > 3:
        keep = authors[:3]
        sep = ", "
        tail = ", 等" if lang_zh else ", et al"
        return sep.join(keep) + tail
    return ", ".join(authors)


def to_gbt7714(paper: dict) -> str:
    """GB/T 7714-2015 参考文献表(顺序编码制条目,不含编号前的 [1])。"""
    journal = paper.get("journal") or ""
    kind = _classify(journal)
    marker = {"article": "J", "phdthesis": "D", "mastersthesis": "D",
              "inproceedings": "C"}[kind]
    text = (paper.get("title") or "")
    is_zh = any("\u4e00" <= ch <= "\u9fff" for ch in
                (text + journal + "".join(paper.get("authors") or [])))
    authors = _gbt_authors(paper.get("authors") or [], is_zh)
    tail = ""
    if kind == "article":
        head = [journal]
        if paper.get("year"):
            head.append(str(paper["year"]))
        if paper.get("volume"):
            v = str(paper["volume"])
            if paper.get("issue"):
                v += f"({paper['issue']})"
            head.append(v)
        # GB/T 7714: 刊名, 年, 卷(期): 页码.
        tail = ", ".join(p for p in head if p)
        if paper.get("pages"):
            tail += f": {paper['pages']}"
        tail += "."
    elif kind in ("phdthesis", "mastersthesis"):
        tail = f"{journal}. {paper.get('year') or ''}".strip() + "."
    else:  # conference
        parts = [journal]
        if paper.get("year"):
            parts.append(str(paper["year"]))
        tail = ", ".join(p for p in parts if p) + "."
    doi = f" DOI:{paper['doi']}." if paper.get("doi") else ""
    return f"{authors}. {text}[{marker}]. {tail}{doi}".replace("..", ".").replace(" .", ".")
