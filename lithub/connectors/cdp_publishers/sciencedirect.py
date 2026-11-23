"""ScienceDirect / Elsevier (10.1016) - three-layer viewer behind TWO
Cloudflare gates and a 5-minute signed url.

Source: skills/cdp-skills/sciencedirect-cdp (migrated verbatim in spirit
from cdp.py:_download_sciencedirect, phase-9 battle code).
Hard rules from the skill:
- ONLY li.ViewPDF a is the current article's pdf. The page carries 30-40
  "View PDF" links for references/recommendations - a text match downloads
  the wrong pdf (坑10). The accessbar renders late: poll up to 90s.
- The signed pdf.sciencedirectassets.com url expires in ~5 min (坑7):
  after navigating to it NEVER reload; if the preview page throws its own
  Cloudflare, the human clears it within the wait - we do not navigate away
  and back unless verification fails.
- The save button sits in the pdf extension iframe's CLOSED shadow DOM:
  DOM.getDocument(pierce) is the only access (坑8); two id=save buttons
  exist and title=下载/Download picks the real one (坑6).
- Cloudflare may gate BOTH the article page (handled by download_via_doi
  before we run) and the pdf preview page (handled here).

DELIVERY REJECTION (live 2026-11-09, 10.1016/j.example...):
  The signed /pdfft?md5=...&pid=... url opened from a bare Page.navigate
  answers Elsevier's own error page:

      There was a problem providing the content you requested
      Reference number: ...   CPE00002

  That is NOT a paywall and NOT Cloudflare: the article page HAD
  li.ViewPDF (a token was minted) and the request reached the delivery
  layer, which rejected it. A bare navigate carries Sec-Fetch-Site: none
  and no Referer, which is exactly what their delivery check dislikes
  (same lesson as IOP's /pdf endpoint). The flow therefore
  a) clicks the real anchor in-page with target forced to _self (keeps
     Referer + Sec-Fetch-Site: same-origin + the session cookies),
  b) if that still gets rejected, goes back to the article page to MINT A
     FRESH token and navigates with the article url as Referer,
  c) fast-fails (~12s) on the CPE error page instead of sitting out the
     whole download window (the old code burned 330s and reported a
     misleading "no new pdf appeared").
"""
import time

import websocket

from lithub.connectors.cdp_publishers._base import (
    _report,
    challenge_gate,
    find_viewer_targets,
    maybe_gate,
    pierce_save_and_click,
    resolve_pdf_href,
    wait_new_pdf,
)

NAME = "sciencedirect"
# NOTE: linkinghub.elsevier.org is deliberately NOT here - it is a JS
# redirector ("Redirecting" page) and must be waited out as a hop host
# (cdp.py _HOP_HOSTS), never treated as a landing page.
DOMAINS = ("sciencedirect.com", "sciencedirectassets.com")
VERIFIED = "pending"  # 2026-09-01: blocked on Cloudflare (needs the human; skill 7/7 in 2026-06)

# li.ViewPDF a = modern article pages. a[href*="pdfft"] = legacy/patent-
# report pages (live #249: the "View PDF" button there is a link-button
# span structure - <span class="link-button-text"><span>View PDF</span></span>
# - with NO li.ViewPDF ancestor; its href is the pdfft endpoint, which is
# the stable anchor across all SD layouts).
SELECTORS = ["li.ViewPDF a", "a[href*='pdfft']", "a.link-button[href*='pdf' i]"]
RENDER_WAIT = 90.0        # accessbar SPA render, skill-mandated 90s
PREVIEW_CHALLENGE_WAIT = 300.0
DOWNLOAD_WAIT = 330.0
CLICK_WAIT = 90.0         # in-page click window before the re-mint attempt
PROBE_SLICE = 12.0        # how often the CPE error page is looked for

# Elsevier's delivery-layer rejection page (see module docstring).
_ERROR_JS = (
    "(function(){var t='';try{t=document.body?document.body.innerText:'';}"
    "catch(e){}t=(t||'').slice(0,4000);"
    "return (/There was a problem providing the content/i.test(t)"
    "||/CPE\\d{5}/.test(t))?'rejected':'';})()"
)

# Old records (1990s Elsevier) have no article page any more: ScienceDirect
# answers with "sorry" PLUS a recommendations carousel whose links are pdfft
# urls, and taking one of those downloads a DIFFERENT paper (live 2026-11-09,
# three records). Detect the page before touching any pdf link.
_MISSING_ARTICLE_JS = (
    "(function(){var t='';try{t=document.body?document.body.innerText:'';}"
    "catch(e){}t=(t||'').toLowerCase();"
    "if(/we (couldn't|could not) find|article is not available|"
    "no longer available|this article.*not available|"
    "抱歉|无法找到|文章不可用|内容不可用/.test(t))return 'missing';"
    "return '';})()"
)


def _click_self_js(sel: str) -> str:
    """Click the anchor IN THE PAGE, forcing same-tab navigation.

    target=_blank would open a second tab (and a script click can be
    popup-blocked - the IOP 坑2 lesson); forcing _self keeps the request as
    a document-initiated same-origin navigation, which is what the delivery
    endpoint expects."""
    return ("(function(sel){var a=document.querySelector(sel);"
            "if(!a)return 'none';"
            "try{if(a.getAttribute('target'))a.setAttribute('target','_self');}"
            "catch(e){}a.click();return 'clicked';})(%r)" % sel)


def _delivery_rejected(dl, ws) -> bool:
    try:
        return (dl.evaluate(ws, _ERROR_JS, timeout=10) or "").strip() == "rejected"
    except Exception:
        return False


def _set_referer(dl, ws, url: str) -> None:
    try:
        dl.send(ws, "Network.enable", timeout=10)
        dl.send(ws, "Network.setExtraHTTPHeaders",
                {"headers": {"Referer": url}}, timeout=10)
    except Exception:
        pass


def _clear_headers(dl, ws) -> None:
    """The page target is reused for the NEXT paper - a stale Referer would
    follow us to another publisher."""
    try:
        dl.send(ws, "Network.setExtraHTTPHeaders", {"headers": {}}, timeout=10)
    except Exception:
        pass


def _wait_file(dl, ws, ctx, total: float) -> tuple[str, object]:
    """-> ("pdf", path) / ("rejected", None) / ("timeout", None).

    Unlike a single wait_new_pdf call this looks for the CPE error page
    between slices, so a rejected delivery is reported in ~12s instead of
    after the full window."""
    deadline = time.time() + total
    while True:
        left = deadline - time.time()
        if left <= 0:
            return "timeout", None
        pdf = wait_new_pdf(dl, ctx, min(PROBE_SLICE, left))
        if pdf:
            return "pdf", pdf
        if _delivery_rejected(dl, ws):
            return "rejected", None


def _viewer_download(dl, ctx, sel: str, viewer_wait: float = 25.0):
    """Chrome pdf viewer fallback (closed shadow DOM pierce). None when no
    viewer page is open, so the caller can try another route."""
    main, ext = find_viewer_targets(
        dl, lambda u: "pdf.sciencedirectassets.com" in u,
        viewer_wait=viewer_wait)
    if not (main and ext):
        return None
    pws = websocket.create_connection(main["webSocketDebuggerUrl"], timeout=60,
                                      suppress_origin=True)
    ews = websocket.create_connection(ext["webSocketDebuggerUrl"], timeout=60,
                                      suppress_origin=True)
    try:
        dl.send(pws, "Browser.setDownloadBehavior",
                {"behavior": "allow",
                 "downloadPath": str(ctx.get("chrome_download_dir")
                                     or ctx["download_dir"]),
                 "eventsEnabled": True}, timeout=10)
        if pierce_save_and_click(dl, ews, attempts=20):
            pdf = wait_new_pdf(dl, ctx, DOWNLOAD_WAIT)
            if pdf:
                return {"status": "downloaded", "pdf_path": str(pdf),
                        "via": "sciencedirect-viewer"}
            return {"status": "error",
                    "reason": "no new pdf appeared before timeout (sd viewer)"}
        return {"status": "error",
                "reason": "pdf-viewer save button not found (shadow dom pierce)"}
    finally:
        for sock in (ews, pws):
            try:
                sock.close()
            except Exception:
                pass


def _abs(dl, ws, href: str) -> str:
    if href.startswith("http"):
        return href
    origin = dl.evaluate(ws, "location.origin", timeout=10) or \
        "https://www.sciencedirect.com"
    return origin + href


def _article_missing(dl, ws) -> bool:
    """True when the landing page says this article is gone (see the JS note).
    Checked BEFORE any pdf link is used: on that page every pdfft anchor
    belongs to a recommended article, not to us."""
    try:
        return (dl.evaluate(ws, _MISSING_ARTICLE_JS, timeout=10) or "").strip() \
            == "missing"
    except Exception:
        return False


def run(dl, ws, ctx) -> dict:
    try:
        art = (dl.evaluate(ws, "location.href", timeout=10) or "").strip()
    except Exception:
        art = ""

    if _article_missing(dl, ws):
        return {"status": "no_pdf_link",
                "reason": "ScienceDirect 显示该文已不可获取(页面只剩推荐文献)；"
                          "页面上的 pdfft 链接属于推荐文章，不能下载"}

    href, sel = resolve_pdf_href(dl, ws, SELECTORS, RENDER_WAIT)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link on the article page ({SELECTORS}, "
                          f"{RENDER_WAIT:.0f}s render wait)"}
    href = _abs(dl, ws, href)

    try:
        # ---- A. real in-page click (Referer + Sec-Fetch-Site preserved) ----
        _report(ctx, "点击 View PDF…")
        clicked = ""
        try:
            clicked = dl.evaluate(ws, _click_self_js(sel), timeout=15) or ""
        except Exception:
            clicked = ""
        if str(clicked).startswith("clicked"):
            state, pdf = _wait_file(dl, ws, ctx, CLICK_WAIT)
            if state == "pdf":
                return {"status": "downloaded", "pdf_path": str(pdf),
                        "via": f"click:{sel}"}
            if state == "rejected":
                _report(ctx, "Elsevier 拒绝了投递(CPE)，回文章页重签链接…")
            else:
                # no file and no error page: the build may have opened the
                # viewer instead of downloading (prefs ignored)
                early = _viewer_download(dl, ctx, sel)
                if early:
                    return early

        # ---- B. re-mint the token, navigate with the article as Referer ----
        if not art.startswith("http"):
            return {"status": "error",
                    "reason": "no article url to re-mint the pdf token from"}
        dl.navigate(ws, art, timeout=ctx["page_timeout"])
        time.sleep(8)
        href2, sel2 = resolve_pdf_href(dl, ws, SELECTORS, RENDER_WAIT)
        if not href2:
            return {"status": "no_pdf_link",
                    "reason": "re-mint failed: the article page lost its "
                              "pdf link (session/entitlement?)"}
        href2 = _abs(dl, ws, href2)
        _set_referer(dl, ws, art)
        _report(ctx, "用文章页 Referer 打开 PDF…")
        dl.navigate(ws, href2, timeout=ctx["page_timeout"])
        time.sleep(8)
        host = dl.evaluate(ws, "location.hostname", timeout=10)
        gated = maybe_gate(ctx, host)
        if gated:
            return gated
        bad = challenge_gate(dl, ws, ctx, PREVIEW_CHALLENGE_WAIT)
        if bad:
            return bad
        state, pdf = _wait_file(dl, ws, ctx, DOWNLOAD_WAIT)
        if state == "pdf":
            return {"status": "downloaded", "pdf_path": str(pdf),
                    "via": "pdf-direct-download"}
        if state == "rejected":
            # Honest label: the token was minted on the article page (so the
            # entitlement exists) and the delivery layer still refused - a
            # plain "no pdf appeared" would send the user hunting plugins.
            return {"status": "delivery_rejected",
                    "reason": "Elsevier 拒绝投递 (CPE00002 'There was a "
                              "problem providing the content'): 重签一次仍被拒"
                              " — 不是缺少插件, 也不是无权限判定, 稍后重试本篇"}
        return _viewer_download(dl, ctx, sel2, viewer_wait=60.0) or {
            "status": "error",
            "reason": "no new pdf appeared before timeout (sd, click+remint)"}
    finally:
        _clear_headers(dl, ws)
