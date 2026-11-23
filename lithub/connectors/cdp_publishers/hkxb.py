"""Acta Aeronautica et Astronautica Sinica (hkxb.buaa.edu.cn).

Live-verified 2026-11-08: doi.org for this journal's 10.7527/* records
answers "DOI Cannot Connect to Server", but the journal site itself serves

    https://hkxb.buaa.edu.cn/CN/<DOI>
    meta[citation_pdf_url] =
        .../CN/article/downloadArticleFile.do?attachType=PDF&id=<id>

The download endpoint only delivers via the browser session (plain requests
return an 8 KB stub), so reset the download behaviour to default and navigate
to the meta URL.
"""
import time

from ._base import _report, wait_new_pdf

NAME = "hkxb"
DOMAINS = ("hkxb.buaa.edu.cn",)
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
                "reason": "HKXB article page has no citation_pdf_url"}
    _report(ctx, "打开 PDF…")
    try:
        dl._browser_call("Browser.setDownloadBehavior",
                         {"behavior": "default"}, timeout=10)
    except Exception:
        try:
            dl.send(ws, "Browser.setDownloadBehavior",
                    {"behavior": "default"}, timeout=10)
        except Exception:
            pass
    cache_bust = meta + (("&" if "?" in meta else "?")
                         + f"v={int(time.time())}")
    dl.navigate(ws, cache_bust)
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": "navigate:meta"}
    return {"status": "error",
            "reason": "HKXB download endpoint did not deliver a file"}
