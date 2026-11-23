"""Tech Science Press (techscience.com) - OA PDFs via citation_pdf_url.

Live-verified 2026-11-08: the article page has a visible
``<a href=".../<id>/pdf">Download PDF</a>``, but that endpoint answers
``text/html`` over plain HTTP. The real PDF is declared in

    <meta name="citation_pdf_url"
          content="https://www.techscience.com/<journal>/v<n>n<n>/<id>/TSP_XX_<id>.pdf">

so fetch the meta URL directly (OA, 5.18 MB complete on #505). If the meta is
missing, click the visible /pdf link as a browser-session fallback.
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "techscience"
DOMAINS = ("techscience.com",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href$="/pdf"]', 'a.download-files-pdf']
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
