"""SSRN (10.2139, preprint repository) - "Download This Paper" click.

Live contract (probed on the open article page 2026-09-18, abstract_id=0000000):

    <a href="Delivery.cfm/<uuid>-MECA.pdf?abstractid=<id>&mirid=1"
       class="button-link primary" data-abstract-id="<id>"
       data-abstract-title="...">Download This Paper</a>

The href is RELATIVE to /sol3/, and resolve_pdf_href returns `a.href`, i.e.
already absolute: https://papers.ssrn.com/sol3/Delivery.cfm/<uuid>-MECA.pdf?...
That endpoint is a plain file delivery (Content-Disposition: attachment), so
there is no viewer and no shadow-DOM pierce -> click_flow, like MDPI/SAGE.

Three things this host does differently:
  - the paper landing page is behind Cloudflare ("请稍候…" / "Just a moment"):
    the batch's domain gate plus challenge wait cover it; a cleared challenge
    leaves the real page in place and the selector then hits.
  - the click is the ONLY route that delivers. Measured 2026-09-18:
    http_direct answered HTML (the delivery endpoint wants the browser
    session), so it is switched OFF here instead of burning a request on
    every download. A "Sign In / Create Account" header shows for anonymous
    visitors too, so its presence says nothing about deliverability.
  - the click does NOT always download: SSRN first navigates to
    /sol3/Data_Integrity_Notice.cfm?abid=<id> ("SSRN Alert", carrying a
    Cloudflare Turnstile iframe) and only delivers once a human has cleared
    that page in this profile (observed live 2026-09-18: the first download
    of a session worked, the next click hit the notice again and a plain
    click_flow then waited out its whole 480s window for a file that was
    never going to arrive). `run` therefore watches the tab url while it
    waits and reports verification_required - the batch keeps Chrome open
    and the retry succeeds.

Cost of using this host (live 2026-09-18, paper #243): SSRN wants a (free)
account. The FIRST click of a session delivered the pdf straight away; every
later click landed on the Data Integrity Notice and would not deliver again.
So the strategy is correct but not unattended-usable - expect to register
once in the dedicated profile. That is a decision for the operator, not
something to work around.

Note for metadata: an SSRN DOI identifies the PREPRINT. When SSRN's own page
says "a final peer reviewed article has now been published", the journal
version has its own DOI and is the better download target.
"""
import time

from lithub.connectors.cdp_publishers._base import (
    click_js,
    resolve_pdf_href,
    wait_new_pdf,
    _report,
)

NAME = "ssrn"
DOMAINS = ("papers.ssrn.com", "ssrn.com")
# 2026-09-18: live download of 10.2139/ssrn.0000000 through this strategy -
# 4,036,291 B, 28 pages, via click:a.button-link[href*="Delivery.cfm"],
# %%EOF at the end (paper #243, which had only Elsevier's 1-page preview)
VERIFIED = "verified-live"

SELECTORS = [
    'a.button-link[href*="Delivery.cfm"]',      # the observed button
    'a[data-abstract-id][href*="Delivery.cfm"]',
    'a[href*="Delivery.cfm"][class*="button-link"]',
    'a[href*="Delivery.cfm"]',
]


#: the page SSRN navigates to instead of delivering (see module docstring)
INTEGRITY_NOTICE = "Data_Integrity_Notice"


#: a click that lands before the page is interactive does nothing at all
#: (live 2026-09-18: the first attempt clicked a page that was still loading,
#: the tab stayed on the article url and the run sat out its whole window) -
#: so the button is re-clicked while waiting
RETRY_CLICK_EVERY = 15.0


def run(dl, ws, ctx) -> dict:
    """click_flow + the SSRN pre-delivery gate, which needs a human once."""
    _report(ctx, "解析页面下载链接…")
    href, sel = resolve_pdf_href(dl, ws, SELECTORS, render_wait=30)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link ({SELECTORS}, 30s wait)"}
    clicked = dl.evaluate(ws, click_js([sel]), timeout=15)
    if not clicked.startswith("clicked:"):
        return {"status": "no_pdf_link", "reason": f"click failed on {sel}"}

    deadline = time.time() + ctx["download_timeout"]
    next_click = time.time() + RETRY_CLICK_EVERY
    while time.time() < deadline:
        # check the FILE first: the gate may already be cleared in this
        # session, in which case the click downloads with no notice at all
        pdf = wait_new_pdf(dl, ctx, 5)
        if pdf:
            return {"status": "downloaded", "pdf_path": str(pdf),
                    "via": f"click:{sel}"}
        url = dl.evaluate(ws, "location.href", timeout=10) or ""
        if INTEGRITY_NOTICE in url:
            return {"status": "verification_required", "keep_chrome_open": True,
                    "reason": "SSRN 要求先通过 Data Integrity Notice"
                              "(含 Cloudflare Turnstile):请在打开的 Chrome "
                              "窗口里完成该页面,然后重试下载"}
        if time.time() >= next_click:
            _report(ctx, "再次点击下载按钮…")
            dl.evaluate(ws, click_js([sel]), timeout=15)
            next_click = time.time() + RETRY_CLICK_EVERY
    return {"status": "error",
            "reason": "no new pdf before timeout (ssrn click_flow)"}
