"""Springer (10.1007, incl. /978- book chapters) - viewer flow.

Source: skills/cdp-skills/springer-cdp. `a.c-pdf-download__link` yields
/content/pdf/{doi}.pdf (relative - entry=navigate absolutizes via origin).
坑2: this site's viewer save button is LOWERCASE cr-icon-button - the shared
SAVE_BUTTON_NAMES tuple already covers both spellings. OA or institution
access required otherwise the link simply does not exist (坑1).
"""
from lithub.connectors.cdp_publishers._base import viewer_flow

NAME = "springer"
DOMAINS = ("link.springer.com",)
VERIFIED = "verified-live"  # 2026-09-01: 10.1007/s00000-000-0000-0 via http-direct

SELECTORS = ["a.c-pdf-download__link"]


def run(dl, ws, ctx) -> dict:
    return viewer_flow(dl, ws, ctx, SELECTORS, entry="navigate",
                       viewer_wait=90.0, download_wait=330.0)
