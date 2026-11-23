"""AIP (10.1063) - viewer flow via the article-pdfLink.

Source: skills/cdp-skills/aip-cdp (silverchair platform, like ASME). The
href is relative (`/aip/{journal}/article-pdf/doi/...`) and lands on the
watermark domain through the viewer. 坑1: plain Page.navigate to the pdf url
does NOT download - the viewer save button click is mandatory (that is why
this is a viewer_flow with entry=navigate, NOT a token bypass).
Optional proxy helps a lot (30-60s loads without it).
"""
from lithub.connectors.cdp_publishers._base import viewer_flow

NAME = "aip"
DOMAINS = ("pubs.aip.org",)
VERIFIED = "verified-live"  # 2026-09-01: 10.1063/1.0000000 (OA) via http-direct; viewer path still pending a subscription case

SELECTORS = ["a.article-pdfLink", "a.pdf", "a.al-link.pdf"]


def run(dl, ws, ctx) -> dict:
    return viewer_flow(dl, ws, ctx, SELECTORS, entry="navigate",
                       viewer_wait=90.0, download_wait=330.0)
