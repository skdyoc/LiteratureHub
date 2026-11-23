"""SIGMA-NOT (sigma-not.pl) - Open Access PDFs behind a JSF button.

Live-verified 2026-11-08: the article page says
"Uwaga - materiał udostępniony w trybie Open Access" and exposes JSF buttons
(no hrefs):

    <button id="pageForm:j_idt127">Pobierz pdf</button>

Clicking it (with the profile's default download behaviour) downloads
<id>.pdf. Select by TEXT, not id: the JSF id can change per article.
"""
import time

from ._base import _report, wait_new_pdf

NAME = "sigma"
DOMAINS = ("sigma-not.pl",)
VERIFIED = "verified-live-2026-11-08"

_CLICK_JS = (
    "(function(){var bs=Array.from(document.querySelectorAll('button,a'));"
    "var b=bs.find(function(x){return /Pobierz pdf/i.test("
    "(x.innerText||'').trim());});"
    "if(!b)return 'none';b.click();return 'clicked';})()"
)


def run(dl, ws, ctx) -> dict:
    try:
        dl._browser_call("Browser.setDownloadBehavior",
                         {"behavior": "default"}, timeout=10)
    except Exception:
        try:
            dl.send(ws, "Browser.setDownloadBehavior",
                    {"behavior": "default"}, timeout=10)
        except Exception:
            pass
    _report(ctx, "点击 Pobierz pdf…")
    if dl.evaluate(ws, _CLICK_JS, timeout=15) != "clicked":
        return {"status": "no_pdf_link",
                "reason": "sigma-not page has no 'Pobierz pdf' button"}
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": "click:Pobierz pdf"}
    return {"status": "error",
            "reason": "sigma-not download button did not deliver a file"}
