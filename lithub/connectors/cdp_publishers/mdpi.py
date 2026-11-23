"""MDPI (10.3390) - direct click download.

Source: skills/cdp-skills/mdpi-cdp (VERIFIED live 2/2 in the 2026-06 batch).
`a.UD_ArticlePDF` is a Content-Disposition: attachment endpoint - the click
saves straight to disk. There is NO pdf viewer on mdpi (trying the viewer
flow is the #1 documented failure). The url carries a ?version= timestamp.
http_direct works because MDPI is OA without a session.
"""
from lithub.connectors.cdp_publishers._base import click_flow

NAME = "mdpi"
DOMAINS = ("mdpi.com",)
VERIFIED = "verified-live"  # smoke 2026-09-01 + 2026-06 batch 2/2

SELECTORS = ["a.UD_ArticlePDF", "a[href*='/pdf']"]


def run(dl, ws, ctx) -> dict:
    return click_flow(dl, ws, ctx, SELECTORS, render_wait=15,
                      http_direct=True)
