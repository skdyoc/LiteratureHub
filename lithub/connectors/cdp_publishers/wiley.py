"""Wiley Online Library (10.1002 / 10.1155 / 10.1111 ...).

Live finding (2026-09-17, 人工陪测打通):
- 裸 /doi/pdf/{doi} 受反爬保护:纯 HTTP 取回 Cloudflare 403
  ("Just a moment..."),Page.navigate 也只渲染成文章页、不下载。
- 有效路径是 /doi/pdfdirect/{doi}?download=true —— Page.navigate 即让
  Chrome 直接落盘真 PDF(实测 10.1155/2020/0000000 -> 4,037,438 B,
  magic %PDF)。
- 账号无权的内容(参考书章节 10.1002/0000000000000.eae032)所有候选 URL
  都被弹回 /doi/abs/,不落文件;此时如实返回 no-access,不伪装成功。
"""
from lithub.connectors.cdp_publishers._base import _report, wait_new_pdf

import time

NAME = "wiley"
DOMAINS = ("onlinelibrary.wiley.com",)
VERIFIED = "verified-live"  # 2026-09-17: 10.1155/2020/0000000 -> 4.0MB pdfdirect

_PDFDIRECT = ("https://onlinelibrary.wiley.com/doi/pdfdirect/"
              "{doi}?download=true")


def run(dl, ws, ctx) -> dict:
    doi = (ctx.get("doi") or "").strip()
    if not doi:
        return {"status": "error", "reason": "no doi in ctx"}
    _report(ctx, "Wiley 直链下载中…")
    dl.navigate(ws, _PDFDIRECT.format(doi=doi), timeout=ctx["page_timeout"])
    # A no-access chapter is bounced to /doi/abs/ within seconds. Waiting the
    # whole download window for a file that will never come made the panel
    # look frozen (live 2026-10-19 #271, 10.1002/0000000000000.eae032): check
    # the landing url while waiting and fail honestly right away.
    deadline = time.time() + ctx["download_timeout"]
    final = ""
    while time.time() < deadline:
        pdf = wait_new_pdf(dl, ctx, min(8.0, max(1.0, deadline - time.time())))
        if pdf:
            return {"status": "downloaded", "pdf_path": str(pdf),
                    "via": "pdfdirect"}
        final = dl.evaluate(ws, "location.href", timeout=10) or ""
        if "/doi/abs/" in final or "/doi/full/" in final:
            return {"status": "error",
                    "reason": "no access for this account (bounced to "
                              f"{final[:80]}); content is not OA"}
        _report(ctx, "Wiley 直链下载中…")
    return {"status": "error",
            "reason": f"no pdf landed within {ctx['download_timeout']:.0f}s "
                      f"(final url {final[:80]})"}
