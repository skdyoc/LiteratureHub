"""CNKI / 中国知网 (kns.cnki.net) - institutional-IP PDF downloads.

Live-verified 2026-11-08 on the host (institutional IP): the article page recognizes
"your institution's name" and exposes a "PDF下载" anchor whose href is a one-time
bar.cnki.net order token. IMPORTANT:

  * navigating that token directly fails ("来源应用不正确(01)") - it is tied
    to the click's source/referer;
  * a plain element.click() is treated as a popup-less gesture and does not
    deliver either. Runtime.evaluate with ``userGesture: true`` DOES and the
    PDF lands (3,343,658 B complete on #195).

chndoi.org DOIs (10.16356/, 10.13224/, 10.16081/, 10.13245/, 10.19912/) are
routed here via connectors.cdp.doi_url_overrides -> link.cnki.net/doi/{doi}.
"""
import time

from ._base import _report, wait_new_pdf

NAME = "cnki"
DOMAINS = ("kns.cnki.net",)
VERIFIED = "verified-live-2026-11-08"

_CLICK_JS = (
    "(function(){var bs=Array.from(document.querySelectorAll('a,button'));"
    "var b=bs.find(function(x){return /PDF\\u4e0b\\u8f7d/.test("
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
    _report(ctx, "点击 CNKI PDF下载…")
    try:
        res = dl.send(ws, "Runtime.evaluate",
                      {"expression": _CLICK_JS, "returnByValue": True,
                       "userGesture": True}, timeout=15)
        clicked = (res.get("result") or {}).get("value")
    except Exception:
        clicked = None
    if clicked != "clicked":
        return {"status": "no_pdf_link",
                "reason": "CNKI page has no 'PDF下载' control"}
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": "click:PDF下载"}
    body = ""
    try:
        body = dl.evaluate(ws,
                           "(document.body?document.body.innerText:'').slice(0,200)",
                           timeout=10)
    except Exception:
        pass
    return {"status": "error",
            "reason": f"CNKI click did not deliver a file ({body[:120]!r})"}
