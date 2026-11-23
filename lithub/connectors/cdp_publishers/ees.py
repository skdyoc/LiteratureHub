"""Energy Equipment and Systems (energyequipsys.com).

Live-verified 2026-11-08: the article page has

    <a class="tag_a pdf_link" target="_blank"
       href="./article_708229_<hash>.pdf">PDF 2.71 M</a>

A JS click with target=_blank did NOT land a file; navigating the tab to the
resolved href did (2,845,760 B complete). The endpoint also rejects plain
requests without the browser session (6.8 KB stub), so use navigate +
wait_new_pdf, then click as a fallback.
"""
import time

from ._base import _report, click_js, resolve_pdf_href, wait_new_pdf

NAME = "ees"
DOMAINS = ("energyequipsys.com",)
VERIFIED = "verified-live-2026-11-08"

# NOTE: the XML galley also carries class "pdf_link" on this site, so the
# .pdf-suffix selector MUST come first (querySelector returns the first hit).
SELECTORS = ['a[href$=".pdf"]', 'a.pdf_link']


def run(dl, ws, ctx) -> dict:
    href, sel = resolve_pdf_href(dl, ws, SELECTORS, render_wait=20)
    if not href:
        return {"status": "no_pdf_link",
                "reason": "EES page has no PDF link"}
    _report(ctx, "打开 PDF…")
    # download_via_doi sets Browser.setDownloadBehavior to the per-paper dir;
    # for this site a PDF NAVIGATION only saves when the profile preference
    # (always_open_pdf_externally) applies, so restore the default behaviour.
    try:
        # Browser.* must go through the browser-level socket; page-level
        # silently does not reset the per-page download override.
        dl._browser_call("Browser.setDownloadBehavior",
                         {"behavior": "default"}, timeout=10)
    except Exception:
        try:
            dl.send(ws, "Browser.setDownloadBehavior",
                    {"behavior": "default"}, timeout=10)
        except Exception:
            pass
    cache_bust = href + (
        ("&" if "?" in href else "?") + f"v={int(time.time())}")
    dl.navigate(ws, cache_bust)
    pdf = wait_new_pdf(dl, ctx,
                       min(120, ctx.get("download_timeout") or 480))
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"navigate:{sel}"}
    # second chance: click the link (some layouts only download on click)
    _report(ctx, "点击 PDF…")
    dl.evaluate(ws, click_js([sel]), timeout=15)
    pdf = wait_new_pdf(dl, ctx, 60)
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"click:{sel}"}
    return {"status": "error",
            "reason": "EES PDF link did not deliver a file"}
