"""SAGE (10.1177) - direct button click download, with CN-mirror fallback.

Source: skills/cdp-skills/sage-cdp. `button[data-id="article-toolbar-pdf"]`
(`aria-label="PDF"` as fallback) saves directly, no viewer. The toolbar is a
Next.js component - render wait matters (坑2). Subscription content without
a session just has no button -> honest no_pdf_link.

China: DOI landing sometimes ends at journals.sagepub.com where the page is
restricted/Cloudflare; the institutional-IP copy lives on sage.cnpereading.com.
When the main-site flow cannot deliver, fall back to the mirror strategy
(`sage_cn`) explicitly - still the same publisher, no generic fallback.
"""
import time

from lithub.connectors.cdp_publishers._base import (click_button_flow,
                                                    HumanActionRequested)
from lithub.connectors.cdp_publishers import sage_cn

NAME = "sage"
DOMAINS = ("sagepub.com",)
VERIFIED = "verified-live; cn-fallback-2026-11-08"

SELECTORS = ['button[data-id="article-toolbar-pdf"]',
             'button[aria-label="PDF"]']


def run(dl, ws, ctx) -> dict:
    # The toolbar control is a <button> with NO href - click it by selector.
    # Keep the main-site attempt short so a restricted/Cloudflare page does
    # not burn the full download window before the CN mirror is tried.
    fast = dict(ctx)
    fast["download_timeout"] = min(90, ctx.get("download_timeout") or 480)
    res = click_button_flow(dl, ws, fast, SELECTORS,
                            wait_s=fast["download_timeout"], render_wait=15)
    if res:
        return res

    doi = ctx.get("doi") or ""
    if not doi:
        return {"status": "no_pdf_link",
                "reason": "SAGE toolbar button did not deliver"}
    # main site failed -> try the institutional-IP mirror. Never swallow a panel
    # action: HumanActionRequested must keep bubbling.
    try:
        dl.navigate(ws, f"https://sage.cnpereading.com/doi/{doi}")
        deadline = time.time() + 20
        while time.time() < deadline:
            host = dl.evaluate(ws, "location.hostname", timeout=10) or ""
            if host.endswith("sage.cnpereading.com"):
                break
            time.sleep(2)
        time.sleep(3)
        cn = sage_cn.run(dl, ws, ctx)
    except HumanActionRequested:
        raise
    except Exception:
        return {"status": "no_pdf_link",
                "reason": "SAGE toolbar button did not deliver"}
    if cn.get("status") == "downloaded":
        cn["via"] = f"fallback-cn({cn.get('via', '')})"
        return cn
    return cn

