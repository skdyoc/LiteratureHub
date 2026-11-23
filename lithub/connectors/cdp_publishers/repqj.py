"""RE&PQJ (repqj.com) - OA PDFs on an OJS platform.

Live-verified 2026-11-08: article page has

    <a class="obj_galley_link pdf" href=".../article/view/<id>/<galley>">572-Rosmin</a>

and meta[citation_pdf_url] points at /article/download/<id>/<galley>.
Fetch the meta URL over plain HTTP (trust_env=False); click the galley as a
fallback.
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "repqj"
DOMAINS = ("repqj.com",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a.obj_galley_link.pdf',
             'a[href*="/article/view/"][href*="/"]']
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
