"""空气动力学学报 (kqdlxxb.xml-journal.net) - OA Chinese journal.

Live-verified 2026-11-08: article page declares

    <meta name="citation_pdf_url"
          content="http://kqdlxxb.xml-journal.net/cn/article/pdf/preview/<doi>.pdf">

The visible "PDF下载" control is javascript:void (no href), so fetch the meta
URL over plain HTTP (trust_env=False). 4,151,513 B complete on #212.
"""
from pathlib import Path

from ._base import _report

NAME = "kqdlxxb"
DOMAINS = ("kqdlxxb.xml-journal.net",)
VERIFIED = "verified-live-2026-11-08"

_META_JS = ("(document.querySelector('meta[name=\"citation_pdf_url\"]')"
            "||{}).content||''")


def run(dl, ws, ctx) -> dict:
    try:
        meta = dl.evaluate(ws, _META_JS, timeout=10) or ""
    except Exception:
        meta = ""
    if not meta.startswith("http"):
        return {"status": "no_pdf_link",
                "reason": "kqdlxxb page has no citation_pdf_url"}
    _report(ctx, "下载 OA PDF…")
    pdf, why = dl.http_fetch_pdf(meta, Path(ctx["download_dir"]))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": "meta-http"}
    return {"status": "error",
            "reason": f"kqdlxxb meta PDF fetch failed: {why}"}
