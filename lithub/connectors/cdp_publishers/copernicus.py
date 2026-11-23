"""Copernicus (10.5194) - viewer flow on a VERY slow OA server.

Source: skills/cdp-skills/copernicus-cdp. Article pages live on
{journal}.copernicus.org (wes.copernicus.org etc.) - the bare parent domain
is the strategy key. 坑1/坑5: pdfs are 4-20MB over slow routes; the viewer
takes 30-60s to appear and downloads need 5+ minutes. click_flow-style
http-direct ALSO works for OA (proven 2/2 in the 2026-06 batch) - the
generic fallback in cdp.py already covers that; here we use the viewer path
with generous timeouts.
"""
from lithub.connectors.cdp_publishers._base import viewer_flow

NAME = "copernicus"
DOMAINS = ("copernicus.org",)
VERIFIED = "verified-live"  # smoke 2026-09-01 via generic flow

SELECTORS = ['a.triangle[href*=".pdf"]', 'a[href$=".pdf"]']


def run(dl, ws, ctx) -> dict:
    # http_direct_first=False: Copernicus pdfs are 10-20MB - a python
    # requests stream crawls for many minutes, while Chrome (prefs:
    # always_open_pdf_externally) downloads it in parallel and much faster.
    # viewer_flow then picks the file up from the chrome incoming dir.
    return viewer_flow(dl, ws, ctx, SELECTORS, entry="navigate",
                       viewer_wait=120.0, download_wait=330.0,
                       http_direct_first=False)
