"""AIAA (10.2514) - direct link click download.

Source: skills/cdp-skills/aiaa-cdp. The pdf link lives at
`a[href*="/doi/pdf/"][href*="download=true"]` (fallback
`a.download.list-button[data-download-files-key="pdf"]`). 坑3/坑5: the page
also carries "Read Now" preview links whose file is a few dozen KB - the
download=true marker is what separates the real pdf. No cloudflare.
"""
from lithub.connectors.cdp_publishers._base import click_flow

NAME = "aiaa"
DOMAINS = ("aiaa.org",)
VERIFIED = "verified-live"  # 2026-09-01: 10.2514/6.0000-000 via click
# NOTE (2026-09-15): arc.aiaa.org NOW serves Cloudflare ("Just a moment...",
# 403 on plain HTTP) - run AIAA batches with the mihomo proxy on
# (connectors.cdp.proxy, see skill mihomo-vpn) and expect the domain-gate
# modal so the human can clear the check when it appears.

SELECTORS = ['a[href*="/doi/pdf/"][href*="download=true"]',
             'a.download.list-button[data-download-files-key="pdf"]']
# 坑3: never accept a link without download=true (Read Now preview trap)
HREF_FILTER = "h.includes('download=true')"


def run(dl, ws, ctx) -> dict:
    return click_flow(dl, ws, ctx, SELECTORS, render_wait=20,
                      http_direct=False, href_filter_js=HREF_FILTER)
