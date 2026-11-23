"""journals.pan.pl (Polish Academy of Sciences, dLibra) - OA PDFs.

Live-verified 2026-11-08: the publication page declares

    <meta name="citation_pdf_url"
          content="http://journals.pan.pl/Content/<edition>/PDF/<id>.pdf">

Fetch it over plain HTTP (trust_env=False). Fallback: the header download
button ``a.js-publication-download`` (href ``.../Content/<id>?format_id=1``).
"""
from pathlib import Path

from ._base import _report, click_flow

NAME = "pan"
DOMAINS = ("journals.pan.pl",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a.js-publication-download', 'a[href*="format_id=1"]']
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
