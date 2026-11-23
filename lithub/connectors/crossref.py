"""Crossref REST API connector (no key required; polite-pool mailto optional).

Docs: https://api.crossref.org/works  —  used for metadata enrichment by title
and by DOI. This connector performs real HTTP calls; failures raise RemoteError.
"""
from __future__ import annotations

import requests

from .base import RemoteError

BASE = "https://api.crossref.org/works"
UA = "LiteratureHub/0.1 (local MVP)"


def _headers(mailto: str | None) -> dict:
    h = {"User-Agent": UA + (f" (mailto:{mailto})" if mailto else "")}
    return h


def _norm_title(t: str) -> str:
    return "".join(ch.lower() for ch in t if ch.isalnum() or ch.isspace()).strip()


def _to_candidate(item: dict) -> dict:
    year = None
    for key in ("published-print", "published-online", "issued", "created"):
        parts = (item.get(key) or {}).get("date-parts") or []
        if parts and parts[0] and parts[0][0]:
            year = parts[0][0]
            break
    return {
        "doi": item.get("DOI"),
        "title": (item.get("title") or [""])[0],
        "authors": [f"{a.get('given', '').strip()} {a.get('family', '').strip()}".strip()
                    for a in item.get("author", [])],
        # structured form: "Méndez López" is ONE family name, and splitting the
        # flattened string on spaces turns it into "López B.M." (2026-11-10)
        "authors_detail": [{"given": (a.get("given") or "").strip(),
                            "family": (a.get("family") or "").strip()}
                           for a in item.get("author", [])],
        "journal": (item.get("container-title") or [""])[0],
        "volume": item.get("volume") or "",
        "issue": item.get("issue") or "",
        "pages": item.get("page") or "",
        "year": year,
        "publisher": item.get("publisher") or "",
    }


def query_by_title(title: str, mailto: str | None = None, timeout: int = 25) -> list[dict]:
    try:
        r = requests.get(BASE, params={"query.bibliographic": title, "rows": 5},
                         headers=_headers(mailto), timeout=timeout)
        r.raise_for_status()
        items = r.json().get("message", {}).get("items", [])
    except Exception as e:  # network / http / json
        raise RemoteError(f"crossref query failed: {type(e).__name__}: {e}") from e
    want = _norm_title(title)
    cands = [_to_candidate(it) for it in items]
    # rank: normalized title equality first, then similarity by token overlap
    def score(c: dict) -> float:
        got = _norm_title(c["title"] or "")
        if want and got == want:
            return 1.0
        tw, gw = set(want.split()), set(got.split())
        return len(tw & gw) / max(len(tw | gw), 1)
    return sorted(cands, key=score, reverse=True)


def get_by_doi(doi: str, mailto: str | None = None, timeout: int = 25) -> dict:
    try:
        r = requests.get(f"{BASE}/{doi}", headers=_headers(mailto), timeout=timeout)
        if r.status_code == 404:
            raise RemoteError(f"crossref: doi not found: {doi}")
        r.raise_for_status()
        return _to_candidate(r.json()["message"])
    except RemoteError:
        raise
    except Exception as e:
        raise RemoteError(f"crossref doi lookup failed: {type(e).__name__}: {e}") from e
