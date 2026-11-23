"""Cambridge Core (cambridge.org).

Live-verified 2026-11-08 (institutional IP, direct). An accessible article exposes
a "Save PDF" control and PDF anchors pointing at aop-cambridge-core:

    <button id="save-pdf-dropdown" data-test-id="buttonSavePDFOptions">
        Save PDF
    </button>
    <a href=".../aop-cambridge-core/content/view/.../....pdf">Save PDF (3 mb)</a>

Primary path: click the PDF anchor directly (proven live). If the anchor is
only rendered after the dropdown is opened (some layouts), click
``#save-pdf-dropdown`` first and retry. No access -> Cambridge renders
"Get access" and neither exists -> honest no_pdf_link.
"""
import json
import time

from ._base import click_flow

NAME = "cambridge"
DOMAINS = ("cambridge.org",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href*="aop-cambridge-core/content/view"]',
             'a[href*="content/view"][href$=".pdf"]']
DROPDOWN_SELECTORS = ['#save-pdf-dropdown',
                      '[data-test-id="buttonSavePDFOptions"]']


def _click_dropdown(dl, ws) -> bool:
    for sel in DROPDOWN_SELECTORS:
        js = ("(function(){var b=document.querySelector(%s);"
              "if(!b)return 'none';b.click();return 'clicked';})()"
              % json.dumps(sel))
        try:
            if dl.evaluate(ws, js, timeout=15) == "clicked":
                time.sleep(1.5)
                return True
        except Exception:
            return False
    return False


def run(dl, ws, ctx) -> dict:
    res = click_flow(dl, ws, ctx, SELECTORS, render_wait=20,
                     http_direct=False)
    if res.get("status") != "no_pdf_link":
        return res
    # Some layouts only put the PDF anchor in the "Save PDF" dropdown menu.
    if _click_dropdown(dl, ws):
        return click_flow(dl, ws, ctx, SELECTORS, render_wait=10,
                          http_direct=False)
    return res
