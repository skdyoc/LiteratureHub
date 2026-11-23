"""OpenAlex REST API connector (no key required; mailto for polite pool)."""
from __future__ import annotations

import requests

from .base import RemoteError

BASE = "https://api.openalex.org/works"


def _to_candidate(w: dict) -> dict:
    year = w.get("publication_year")
    host = (w.get("primary_location") or {}).get("source") or {}
    pdf_urls = []
    for loc in ([w.get("best_oa_location")] +
                [w.get("primary_location")] +
                list(w.get("locations") or [])):
        if not loc:
            continue
        for key in ("url_for_pdf", "pdf_url"):
            u = loc.get(key)
            if u and u not in pdf_urls:
                pdf_urls.append(u)
    return {
        "doi": (w.get("doi") or "").replace("https://doi.org/", ""),
        "title": w.get("display_name") or "",
        "authors": [(a.get("author") or {}).get("display_name") or ""
                    for a in w.get("authorships", [])],
        "journal": host.get("display_name") or "",
        "volume": w.get("biblio", {}).get("volume") or "",
        "issue": w.get("biblio", {}).get("issue") or "",
        "pages": (f'{w.get("biblio", {}).get("first_page") or ""}'
                  f'-{w.get("biblio", {}).get("last_page") or ""}').strip("-"),
        "year": year,
        "cited_by": w.get("cited_by_count"),
        "is_oa": bool((w.get("open_access") or {}).get("is_oa")),
        "oa_url": (w.get("open_access") or {}).get("oa_url"),
        "pdf_urls": pdf_urls,
    }


def _get(params: dict, mailto: str | None, timeout: int = 25) -> dict:
    try:
        if mailto:
            params["mailto"] = mailto
        r = requests.get(BASE, params=params, timeout=timeout)
        r.raise_for_status()
        return r.json()
    except Exception as e:
        raise RemoteError(f"openalex query failed: {type(e).__name__}: {e}") from e


def search_by_title(title: str, mailto: str | None = None) -> list[dict]:
    data = _get({"filter": f'title.search:{title}', "per-page": 5}, mailto)
    return [_to_candidate(w) for w in data.get("results", [])]


def get_by_doi(doi: str, mailto: str | None = None) -> dict | None:
    data = _get({"filter": f"doi:{doi}", "per-page": 1}, mailto)
    results = data.get("results", [])
    return _to_candidate(results[0]) if results else None
