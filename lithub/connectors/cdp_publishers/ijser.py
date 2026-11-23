"""IJSER (ijser.in) - Open Access PDFs via citation_pdf_url.

Live-verified 2026-11-08: abstract page declares

    <meta name="citation_pdf_url"
          content="https://www.ijser.in/archives/<vol>/<paper>.pdf">

Fetch over plain HTTP (trust_env=False); fallback click the ".pdf" anchor.
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "ijser"
DOMAINS = ("ijser.in",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href$=".pdf"]']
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
    return click_flow(dl, ws, ctx, SELECTORS, render_wait=15,
                      http_direct=True)
