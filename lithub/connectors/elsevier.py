"""Elsevier (Scopus Search + ScienceDirect Article) connector.

Real implementation of the two endpoints the skill chain uses:
- GET https://api.elsevier.com/content/search/scopus?query=...
- GET https://api.elsevier.com/content/article/doi/{doi}

Requires an institutional/personal API key; without the key file it raises
NotConfigured (verified: the endpoint answers 401 AUTHENTICATION_ERROR for
anonymous calls).
"""
from __future__ import annotations

from pathlib import Path

import requests

from .base import NotConfigured, RemoteError

SEARCH_URL = "https://api.elsevier.com/content/search/scopus"
ARTICLE_URL = "https://api.elsevier.com/content/article/doi/"


def _key_from_file(path: Path) -> str:
    if not path.is_file():
        raise NotConfigured(
            "elsevier",
            f"create file {path} containing your Scopus API key (apply at "
            "https://dev.elsevier.com); see README")
    key = path.read_text(encoding="utf-8").strip().splitlines()[0]
    if not key:
        raise NotConfigured("elsevier", f"{path} is empty")
    return key


def _check(r: requests.Response) -> None:
    if r.status_code in (401, 403):
        raise RemoteError(f"elsevier rejected the api key (http {r.status_code}): "
                          f"{r.text[:200]}")
    r.raise_for_status()


def scopus_search(query: str, api_key_file: Path, start: int = 0,
                  count: int = 10, timeout: int = 30) -> dict:
    key = _key_from_file(api_key_file)
    try:
        r = requests.get(SEARCH_URL, params={"query": query, "start": start,
                                             "count": count, "view": "STANDARD"},
                         headers={"X-ELS-APIKey": key, "Accept": "application/json"},
                         timeout=timeout)
        _check(r)
        data = r.json().get("search-results", {})
    except RemoteError:
        raise
    except Exception as e:
        raise RemoteError(f"elsevier search failed: {type(e).__name__}: {e}") from e
    entries = []
    for e in data.get("entry", []):
        entries.append({
            "doi": e.get("prism:doi"),
            "title": (e.get("dc:title") or "").strip(),
            "journal": e.get("prism:publicationName"),
            "year": (e.get("prism:coverDate") or "")[:4] or None,
            "authors": (e.get("dc:creator") or "").split("; ") if e.get("dc:creator") else [],
            "citedby": e.get("citedby-count"),
        })
    return {"total": int(data.get("opensearch:totalResults", 0)),
            "start": int(data.get("opensearch:startIndex", 0)),
            "entries": entries}


def article_abstract(doi: str, api_key_file: Path, timeout: int = 30) -> str:
    """ScienceDirect Article API - abstract retrieval (JSON view)."""
    key = _key_from_file(api_key_file)
    try:
        r = requests.get(ARTICLE_URL + doi,
                         headers={"X-ELS-APIKey": key, "Accept": "application/json"},
                         timeout=timeout)
        _check(r)
        core = (r.json().get("full-text-retrieval-response") or {})
        return core.get("coredata", {}).get("dc:description") or ""
    except RemoteError:
        raise
    except Exception as e:
        raise RemoteError(f"elsevier article fetch failed: {type(e).__name__}: {e}") from e


def article_authors(doi: str, api_key_file: Path, timeout: int = 30) -> list[str]:
    """The FULL author list of a Scopus record.

    `scopus_search` reads `dc:creator`, which carries ONLY the first author -
    importing from search results therefore stored one author at confidence
    0.95, and that high-confidence truncated list then blocked every later
    correction (2026-11-10: 478 of 592 library papers were stuck with a single
    author). The Abstract Retrieval record carries the whole list, so imports
    ask it before writing authors.
    """
    key = _key_from_file(api_key_file)
    try:
        r = requests.get(ARTICLE_URL + doi,
                         headers={"X-ELS-APIKey": key,
                                  "Accept": "application/json"},
                         timeout=timeout)
        _check(r)
        core = (r.json().get("full-text-retrieval-response") or {}).get("core") or {}
    except RemoteError:
        raise
    except Exception as e:
        raise RemoteError(
            f"elsevier authors fetch failed: {type(e).__name__}: {e}") from e

    out: list[str] = []
    for a in ((core.get("authors") or {}).get("author") or []):
        surname = (a.get("ce:surname") or a.get("surname") or "").strip()
        given = (a.get("ce:given-name") or a.get("given-name") or "").strip()
        if surname:
            initials = "".join(p[0].upper() + "."
                               for p in given.split() if p[:1].isalpha())
            out.append(f"{surname} {initials}".strip())
        elif a.get("ce:indexed-name"):
            out.append(str(a["ce:indexed-name"]).strip())
    if not out:
        creator = (core.get("coredata") or {}).get("dc:creator") or ""
        out = [p.strip() for p in creator.split(";") if p.strip()]
    return out
