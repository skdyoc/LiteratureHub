"""IEEE Xplore (ieeexplore.ieee.org).

Live-verified 2026-11-08 on the host: the page shows
"Access provided by: <your institution>", and

    https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber=<id>

returns the PDF (2,369,094 B complete on document/9082683). Navigate there
with the profile's default download behaviour; the arnumber comes from the
document URL or any anchor containing arnumber=.

Institutional subscription is NOT complete: 2026-11-09 stampPDF answered with an
error page for 10.1109/XXXXX00000.2026.00000000, .../YYYYY00000.2026.00000000
and .../ZZZZZ.2026.0000000 while neighbouring records still downloaded. Those
are upcoming/early-access items the institution has not been licensed for.
Before giving up, ask OpenAlex for an open-access copy (arXiv / repository
pdf_url) - ZZZZZ.2026.0000000 has https://arxiv.org/pdf/0000.00000, which
fetched as a complete 14.3 MB pdf.
"""
import re
import time
from pathlib import Path

from ._base import _report, wait_new_pdf

NAME = "ieee"
DOMAINS = ("ieeexplore.ieee.org",)
VERIFIED = "verified-live-2026-11-08"

_ARN_JS = (
    "(function(){var m=location.href.match(/\\/document\\/(\\d+)/);"
    "if(m)return m[1];"
    "var a=document.querySelector('a[href*=\"arnumber=\"]');"
    "if(!a)return '';var n=a.href.match(/arnumber=(\\d+)/);"
    "return n?n[1]:'';})()"
)


def _oa_pdf(dl, ctx):
    """Open-access fallback: (path, url) or None. OpenAlex lists
    best_oa_location first, so an arXiv/repository copy wins over a
    publisher pdf_url that would just re-hit the same paywall."""
    doi = (ctx.get("doi") or "").strip()
    if not doi:
        return None
    try:
        from lithub.connectors import openalex
        cand = openalex.get_by_doi(doi)
    except Exception:
        return None
    for url in (cand or {}).get("pdf_urls") or []:
        try:
            saved, _why = dl.http_fetch_pdf(url, Path(ctx["download_dir"]))
        except Exception:
            saved = None
        if saved:
            return saved, url
    return None


def run(dl, ws, ctx) -> dict:
    try:
        arn = dl.evaluate(ws, _ARN_JS, timeout=10) or ""
    except Exception:
        arn = ""
    if not arn:
        return {"status": "no_pdf_link",
                "reason": "IEEE page has no arnumber/document id"}
    try:
        dl._browser_call("Browser.setDownloadBehavior",
                         {"behavior": "default"}, timeout=10)
    except Exception:
        try:
            dl.send(ws, "Browser.setDownloadBehavior",
                    {"behavior": "default"}, timeout=10)
        except Exception:
            pass
    _report(ctx, "下载 IEEE PDF…")
    url = ("https://ieeexplore.ieee.org/stampPDF/getPDF.jsp"
           f"?tp=&arnumber={arn}&v={int(time.time())}")
    dl.navigate(ws, url)
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"stampPDF:{arn}"}
    _report(ctx, "IEEE 未投递，查开放获取副本(OpenAlex)…")
    oa = _oa_pdf(dl, ctx)
    if oa:
        saved, src = oa
        return {"status": "downloaded", "pdf_path": str(saved),
                "via": f"openalex-oa:{src}"}
    return {"status": "error",
            "reason": f"IEEE stampPDF did not deliver a file (arnumber "
                      f"{arn}); OpenAlex has no OA pdf either "
                      f"(10.1109 上有机构未授权的 early-access)"}
