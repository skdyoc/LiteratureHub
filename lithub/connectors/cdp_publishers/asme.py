"""ASME (10.1115) - redirect-token plain-HTTPS bypass.

Source: skills/cdp-skills/asme-cdp. silverchair platform. The pdf link
(`a.article-pdfLink`, fallback `a[data-doctype="contentPdf"]`) redirects to
watermark02.silverchair.com/...pdf?token=... - Issue1 of the skill documents
at length that the viewer/setDownloadBehavior path TIMES OUT on ASME; the
proven route is: navigate, read location.href after the redirect chain,
fetch that final url over plain HTTPS. Needs institution access (403
without it - the fetch fails honestly).
"""
from lithub.connectors.cdp_publishers._base import token_bypass_flow

NAME = "asme"
DOMAINS = ("asme.org",)
VERIFIED = "verified-live"  # 2026-09-01: 10.1115/XX0000-00000 via token-bypass (+ 2026-06 batch 8/8)

SELECTORS = ["a.article-pdfLink", 'a[data-doctype="contentPdf"]']


def run(dl, ws, ctx) -> dict:
    return token_bypass_flow(dl, ws, ctx, SELECTORS, settle=5.0)
