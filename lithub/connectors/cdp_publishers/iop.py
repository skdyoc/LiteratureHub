"""IOP (10.1088) - viewer flow with two hard requirements.

Source: skills/cdp-skills/iop-cdp.
1. entry MUST be navigate: `a.wd-jnl-art-pdf-button-main` is target=_blank
   and a JS click is popup-blocked (坑2). Take the href, Page.navigate it.
2. The pdf page url ends in the PATH segment /pdf - NOT a .pdf extension
   (坑1: url.includes('.pdf') never matches). main_match below.
REQUIRES the Mihomo/Clash proxy in practice (connectors.cdp.proxy =
http://127.0.0.1:7890); without it pages take 30-60s and CAPTCHAs are more
likely (坑9: when one appears, only the human can clear it - the shared
challenge wait covers that; downloads of 10-20MB files need a long
download_wait, the skill mandates 1200s).
"""
from lithub.connectors.cdp_publishers._base import viewer_flow

NAME = "iop"
DOMAINS = ("iopscience.iop.org",)
VERIFIED = "verified-live"  # 2026-09-01: 10.1088/1742-6596/0000/1/000000 via mihomo proxy + pdf-direct-download (prefs); needs connectors.cdp.proxy=http://127.0.0.1:7890 (see skill mihomo-vpn)

SELECTORS = ["a.wd-jnl-art-pdf-button-main", "a[href$='/pdf']"]

# Institutional entitlement check. IOP renders NO pdf button on content the
# institutional IP cannot read, and the page instead offers Purchase/Rent (live
# 2026-11-09: 10.1088/0000-0000/000000 = zero pdf links, "Purchase" x3).
# Without this probe viewer_flow sat out its 30s render wait and reported
# no_pdf_link, which reads like a selector bug instead of "no access".
_PAYWALL_JS = (
    "(function(){"
    "if(document.querySelector('a.wd-jnl-art-pdf-button-main'))return 'has';"
    "var t='';try{t=document.body?document.body.innerText:'';}catch(e){}"
    "t=(t||'').slice(0,20000);"
    "var buys=(t.match(/\\b(Purchase|Rent|Buy this article)\\b/g)||[]).length;"
    "return buys>=2?'paywall':'';})()"
)


def _main_match(url: str) -> bool:
    return "iopscience" in url and "/pdf" in url


def _before_navigate(dl, ws, ctx, href):
    """Attach the article page as Referer before opening /pdf.

    Live 2026-11-09: a bare Page.navigate('/pdf') gets IOP's
    "We are sorry, an error has occurred" page; the article session/referer
    is what the PDF endpoint expects. IOP sits behind Radware, so the human
    may first need to tick the challenge on the article page.
    """
    try:
        art = dl.evaluate(ws, "location.href", timeout=10) or ""
        if art:
            dl.send(ws, "Network.enable", timeout=10)
            dl.send(ws, "Network.setExtraHTTPHeaders",
                    {"headers": {"Referer": art}}, timeout=10)
    except Exception:
        pass
    return None


def _paywalled(dl, ws) -> bool:
    try:
        return (dl.evaluate(ws, _PAYWALL_JS, timeout=10) or "").strip() == "paywall"
    except Exception:
        return False


def run(dl, ws, ctx) -> dict:
    if _paywalled(dl, ws):
        return {"status": "no_access",
                "reason": "IOP 页面没有 PDF 入口、只给 Purchase/Rent："
                          "机构 IP 无此篇权限(不是选择器问题)"}
    return viewer_flow(dl, ws, ctx, SELECTORS, entry="navigate",
                       main_match=_main_match, viewer_wait=120.0,
                       download_wait=1200.0, http_direct_first=False,
                       before_navigate=_before_navigate)
