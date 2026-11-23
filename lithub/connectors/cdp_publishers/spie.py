"""SPIE Digital Library (spiedigitallibrary.org).

Live-verified 2026-11-08 (institutional IP, direct): the article page is behind an
Imperva/Incapsula challenge for the first seconds; after it resolves (one
reload helps), the download control is a plain <button> with NO href:

    <button id="download-get-access-button"
            aria-label="Download PDF of this article">PDF</button>

Clicking it downloads directly with the institutional session. Do not rely on
meta[citation_pdf_url]: navigating it bounces back to the article page.
"""
import time

from ._base import click_button_flow

NAME = "spie"
DOMAINS = ("spiedigitallibrary.org",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['#download-get-access-button',
             'button[aria-label="Download PDF of this article"]']

_STATE_JS = (
    "JSON.stringify({btn:!!document.querySelector("
    "'#download-get-access-button'),"
    "imperva:/_Incapsula_Resource|Incapsula/i.test("
    "document.documentElement.innerHTML),title:document.title})"
)


def run(dl, ws, ctx) -> dict:
    # Imperva challenge: body can be empty for 10-20s. Poll for the button and
    # reload once if we are visibly on the challenge page (live 2026-11-08).
    start = time.time()
    deadline = start + 40
    reloaded = False
    while time.time() < deadline:
        try:
            state = dl.evaluate(ws, _STATE_JS, timeout=10) or ""
        except Exception:
            state = ""
        if '"btn":true' in state:
            break
        if (not reloaded and time.time() - start > 10
                and '"imperva":true' in state):
            try:
                dl.send(ws, "Page.reload", {"ignoreCache": True})
            except Exception:
                pass
            reloaded = True
        time.sleep(2)
    res = click_button_flow(
        dl, ws, ctx, SELECTORS,
        wait_s=min(150, ctx.get("download_timeout") or 480),
        render_wait=8)
    if res:
        return res
    return {"status": "no_pdf_link",
            "reason": "SPIE download button did not deliver "
                      "(Imperva challenge or no subscription)"}
