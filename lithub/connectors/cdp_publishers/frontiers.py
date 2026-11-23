"""Frontiers (frontiersin.org) - OA PDFs via citation_pdf_url.

Live-verified 2026-11-08: the page button is

    <a class="DownloadArticleButton__action"
       href=".../articles/<doi>/pdf">
      <div class="DownloadArticleButton__flex">Download PDF</div>
    </a>

and the same URL is declared in meta[citation_pdf_url]. Frontiers is OA, so
fetch that URL over plain HTTP (Session trust_env=False). If the meta is
missing, click the button as a browser-session fallback.
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "frontiers"
DOMAINS = ("frontiersin.org",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a.DownloadArticleButton__action', 'a[href$="/pdf"]']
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
