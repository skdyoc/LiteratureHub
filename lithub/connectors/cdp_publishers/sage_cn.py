"""SAGE China mirror (sage.cnpereading.com) - institutional-IP download.

SAGE CN does NOT expose ``/doi/pdf/<doi>``. The article page pairs each DOI
with an opaque 32-hex ``articleId``; the visible "PDF" button calls
``/website/journal/download?articleId=...``.
Reference implementation: Rimagination/scansci-pdf ``sources/sage_cn.py``.

Primary path (live-verified 2026-11-08): replay that endpoint over plain HTTPS
with the browser's own cookies + a controlled short filename. This avoids two
live failures seen with the click path:
  * the server-supplied name is the full ~230-char title, which blows past
    Windows' 260-char path limit and dies with FILE_FAILED;
  * clicking the wrong "PDF" element can answer the 12-byte "无权下载" text.
The click path is kept only as a fallback.

Institutional IP + direct connection is mandatory: with a bare --proxy-server the
mirror shows "未订阅" (2026-11-08). requests runs with trust_env=False for the
same reason.
"""
import json
import re
from pathlib import Path

import requests

from lithub.pdfcheck import is_complete

from ._base import HumanActionRequested, click_button_flow

NAME = "sage_cn"
DOMAINS = ("sage.cnpereading.com",)
VERIFIED = "verified-live-2026-11-08"

ARTICLE_URL = "https://sage.cnpereading.com/doi/{doi}"
DOWNLOAD_URL = "https://sage.cnpereading.com/website/journal/download"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/153.0.0.0 Safari/537.36")
_AID_RE = re.compile(
    r'articleId\s*":\s*"([A-F0-9]{32})"\s*,\s*"doi\s*":\s*"([^"<]+)', re.I)


def _cookies(dl, ws) -> dict:
    """Cookies of the real browser session (JSESSIONID etc.)."""
    try:
        dl.send(ws, "Network.enable", timeout=10)
        res = dl.send(ws, "Network.getCookies",
                      {"urls": ["https://sage.cnpereading.com/"]}, timeout=10)
        return {c["name"]: c["value"] for c in (res.get("cookies") or [])}
    except Exception:
        return {}


def _article_id(html: str, doi: str) -> str:
    """The 32-hex id paired with THIS doi (the page lists related papers too)."""
    norm = (html or "").replace('\\"', '"').replace('\\/', '/')
    wanted = (doi or "").strip().lower()
    for m in _AID_RE.finditer(norm):
        if m.group(2).replace("\\", "").strip().lower() == wanted:
            return m.group(1)
    return ""


def _http_flow(dl, ws, ctx):
    """articleId replay with browser cookies. None = fall back to the click."""
    doi = (ctx.get("doi") or "").strip()
    if not doi:
        return None
    session = requests.Session()
    session.trust_env = False            # never pick up a machine-level proxy
    session.headers.update({"User-Agent": UA,
                            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})
    session.cookies.update(_cookies(dl, ws))
    article_url = ARTICLE_URL.format(doi=doi)
    try:
        page = session.get(article_url, timeout=30, allow_redirects=True)
        if page.status_code >= 400:
            return None
        aid = _article_id(page.text, doi)
        if not aid:
            return None
        resp = session.get(
            DOWNLOAD_URL, params={"articleId": aid},
            headers={"Referer": article_url, "Accept": "application/pdf,*/*"},
            stream=True, timeout=60)
        first = next(resp.iter_content(8192), b"")
        if first[:5] != b"%PDF-":
            text = first.decode("utf-8", "replace")
            if "无权下载" in text or "未订阅" in text:
                return {"status": "error",
                        "reason": "SAGE CN 无权下载/未订阅 - the institution "
                                  "does not cover this article"}
            return None
        dst = Path(ctx["download_dir"]) / f"sage-cn-{aid[:12]}.pdf"
        with open(dst, "wb") as f:
            f.write(first)
            for chunk in resp.iter_content(1 << 20):
                if chunk:
                    f.write(chunk)
        if not is_complete(dst):
            dst.unlink(missing_ok=True)
            return None
        return {"status": "downloaded", "pdf_path": str(dst),
                "via": "sage-cn-http"}
    except (requests.RequestException, OSError):
        return None


def _page_state(dl, ws) -> dict:
    js = ("JSON.stringify((function(){var t=document.body?"
          "document.body.innerText:'';return {url:location.href,"
          "title:document.title,text:t.slice(0,2500)};})())")
    raw = dl.evaluate(ws, js, timeout=30) or "{}"
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return {}


def run(dl, ws, ctx) -> dict:
    # 1) replay the site's own download endpoint (fast, short filename)
    out = _http_flow(dl, ws, ctx)
    if out:
        return out

    # 2) fallback: the page's PDF button, then the articleId navigation.
    # Guard against a dead/blank browser: without the article page there is
    # nothing to click, and wait_new_pdf would otherwise burn its full window.
    try:
        state = _page_state(dl, ws)
    except Exception as e:
        return {"status": "error",
                "reason": f"SAGE CN article page unreachable "
                          f"({type(e).__name__}); the CDP browser may be "
                          "closed - restart the service/batch"}
    url = state.get("url") or ""
    title = state.get("title") or ""
    text = state.get("text") or ""
    if not url or "Discover world-class research" in title:
        return {"status": "error",
                "reason": "SAGE CN did not load the article page "
                          f"(title={title[:60]!r}); the institutional session "
                          "or browser is not usable"}
    if "未订阅" in text or "获取权限" in text:
        return {"status": "error",
                "reason": "SAGE CN shows 未订阅/获取权限 - check that Chrome is "
                          "NOT using a foreign proxy and that the institution "
                          "session is active"}
    try:
        clicked = click_button_flow(
            dl, ws, ctx,
            ['button[data-id="article-toolbar-pdf"]',
             'button[aria-label="PDF"]'],
            wait_s=min(120, ctx.get("download_timeout") or 480),
            render_wait=15)
    except HumanActionRequested:
        raise
    except Exception as e:
        return {"status": "error",
                "reason": f"SAGE CN click failed ({type(e).__name__}); browser "
                          "may be closed - restart the service/batch"}
    if clicked:
        return clicked
    return {"status": "no_pdf_link",
            "reason": "SAGE CN page had no usable PDF button/articleId"}
