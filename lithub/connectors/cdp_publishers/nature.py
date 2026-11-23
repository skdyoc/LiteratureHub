"""Nature / Scientific Reports (nature.com) - OA PDFs via citation_pdf_url.

Live-verified 2026-11-08: Scientific Reports exposes

    <a href=".../articles/<id>.pdf">Download PDF</a>

and the same URL is in meta[citation_pdf_url]. Fetch it over plain HTTP
(trust_env=False, OA). Paywalled Nature articles fall through to the click
path, which will honestly fail if the institution has no access.
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "nature"
DOMAINS = ("nature.com",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href$=".pdf"]', 'a[href*="/articles/"][href$=".pdf"]']
_META_JS = ("(document.querySelector('meta[name=\"citation_pdf_url\"]')"
            "||{}).content||''")


def run(dl, ws, ctx) -> dict:
    try:
        meta = dl.evaluate(ws, _META_JS, timeout=10) or ""
    except Exception:
        meta = ""
    if meta.startswith("http"):
        _report(ctx, "下载 OA PDF…")
        pdf, why = dl.http_fetch_pdf(meta, Path(ctx["download_dir"]))
        if pdf:
            return {"status": "downloaded", "pdf_path": str(pdf),
                    "via": "meta-http"}
    return click_flow(dl, ws, ctx, SELECTORS, render_wait=20,
                      http_direct=False)
