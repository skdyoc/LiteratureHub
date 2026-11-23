"""RWTH Aachen repository (publications.rwth-aachen.de).

Live-verified 2026-11-08: the record page lists

    <a href=".../record/<id>/files/<id>.pdf">PDF</a>

The direct URL answers text/html to plain requests (no session), so navigate
the browser to it. As with EES, reset the download-behaviour override to
default first, otherwise the PDF opens in the viewer instead of downloading.
"""
import time

from ._base import _report, click_js, resolve_pdf_href, wait_new_pdf

NAME = "rwth"
DOMAINS = ("publications.rwth-aachen.de",)
VERIFIED = "verified-live-2026-11-08"

SELECTORS = ['a[href*="/files/"][href$=".pdf"]', 'a[href$=".pdf"]']


def run(dl, ws, ctx) -> dict:
    href, sel = resolve_pdf_href(dl, ws, SELECTORS, render_wait=20)
    if not href:
        return {"status": "no_pdf_link",
                "reason": "RWTH record has no PDF link"}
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
    cache_bust = href + (("&" if "?" in href else "?")
                         + f"v={int(time.time())}")
    dl.navigate(ws, cache_bust)
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"navigate:{sel}"}
    _report(ctx, "点击 PDF…")
    dl.evaluate(ws, click_js([sel]), timeout=15)
    pdf = wait_new_pdf(dl, ctx, 60)
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"click:{sel}"}
    return {"status": "error",
            "reason": "RWTH PDF link did not deliver a file"}
