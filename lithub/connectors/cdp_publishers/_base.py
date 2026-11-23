"""Strategy contract, registry and shared flow templates.

Three battle-tested flow shapes (from skills/cdp-skills, all proven live):
  click_flow        - article-page selector click downloads directly
                      (MDPI / SAGE / AIAA)
  viewer_flow       - pdf opens in Chrome's viewer; pierce the closed shadow
                      DOM and click the real save button
                      (AIP / Copernicus / IOP / Springer / ScienceDirect)
  token_bypass_flow - navigate to the pdf link, read the final redirected
                      url, plain-HTTPS fetch (ASME)

`dl` is the CdpDownloader instance; `ws` the page-target websocket;
`ctx` the download context dict (see package __init__ docstring).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable

RunFn = Callable[..., dict]

_CHALLENGE_MARKERS = ("just a moment", "verify you are human", "attention required",
                      "checking your browser", "请稍候", "security verification")
# Chrome's built-in pdf viewer (closed shadow DOM, needs DOM pierce)
PDF_EXT_MARKER = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai"
SAVE_BUTTON_NAMES = ("CR-ICON-BUTTON", "cr-icon-button")  # springer is lowercase


class PublisherStrategy:
    def __init__(self, name: str, domains: tuple[str, ...], run: RunFn):
        self.name, self.domains, self.run = name, tuple(domains), run

    def matches(self, host: str) -> bool:
        h = (host or "").lower()
        return any(h == d or h.endswith("." + d) for d in self.domains)


def make_strategy(name: str, domains, run: RunFn) -> PublisherStrategy:
    return PublisherStrategy(name, domains, run)


class PublisherRegistry:
    def __init__(self) -> None:
        self._strategies: list[PublisherStrategy] = []

    def register(self, s: PublisherStrategy) -> None:
        self._strategies.append(s)

    def resolve(self, host: str) -> PublisherStrategy | None:
        return next((s for s in self._strategies if s.matches(host)), None)



def find_node(node: dict, pred) -> dict | None:
    """Recursive search over a DOM.getDocument(pierce=true) tree, descending
    into shadow roots (closed shadow DOM of the Chrome pdf viewer)."""
    attrs = node.get("attributes") or []
    am = {attrs[i]: attrs[i + 1] for i in range(0, len(attrs) - 1, 2)}
    if pred(node.get("nodeName", ""), am):
        return node
    for sr in node.get("shadowRoots") or []:
        found = find_node(sr, pred)
        if found:
            return found
    for c in node.get("children") or []:
        found = find_node(c, pred)
        if found:
            return found
    return None


# ---- shared primitives over the downloader --------------------------------


class HumanActionRequested(Exception):
    """The human pressed a panel button (跳过本篇/重试本篇/结束整批) while the
    flow was running. Raised from the progress callback and MUST propagate:
    swallowing it would consume the click and keep the download going (live
    2026-10-19: a Wiley wait held a 跳过本篇 click for the full 8-minute
    download timeout, then dropped it)."""


def _report(ctx, stage: str) -> None:
    """Live per-paper stage for the UI (no-op when no worker is attached).

    Ordinary callback errors are swallowed - a cosmetic status update must
    never kill a flow - but human actions are control flow, not cosmetics."""
    cb = ctx.get("report")
    if cb:
        try:
            cb(stage)
        except HumanActionRequested:
            raise
        except Exception:
            pass


def resolve_pdf_href(dl, ws, selectors: list[str], render_wait: float = 15.0,
                     href_filter_js: str = "") -> tuple[str, str]:
    """Poll until one of `selectors` yields a link (SPAs render late - the
    skills all mandate 15s+). `href_filter_js` is a JS expression over `href`
    that must be truthy (AIAA: href.includes('download=true'))."""
    js = ("(function(){var sels=%s;for(var i=0;i<sels.length;i++){"
          "var a=document.querySelector(sels[i]);"
          "if(a){var h=a.href||a.getAttribute('href')||'';"
          "if(h && (%s)){return h+'\\n'+sels[i];}}}"
          "return '';})()" % (json_dumps(selectors), href_filter_js or "true"))
    deadline = time.time() + render_wait
    while True:
        out = dl.evaluate(ws, js, timeout=15) or ""
        if out.strip():
            href, _, sel = out.partition("\n")
            return href, sel
        if time.time() >= deadline:
            return "", ""
        time.sleep(3)


def json_dumps(obj) -> str:
    import json
    return json.dumps(obj)


def wait_new_pdf(dl, ctx: dict, timeout: float) -> Path | None:
    """Wait for the download; tick the panel periodically so 跳过本篇/重试本篇
    pressed during a long download are acted on within seconds, not after the
    whole timeout."""
    tick = None
    if ctx.get("report"):
        tick = lambda: _report(ctx, "等待文件落盘…")
    return dl.wait_new_pdf(ctx["pre_existing"], Path(ctx["download_dir"]),
                           timeout, tick=tick)


def maybe_gate(ctx: dict, host: str) -> dict | None:
    """Per-domain human gate for a NEW host (phase-8 rule: first visit of each
    domain pauses until the human confirms). Returns a cancelled result or
    None to proceed."""
    gate = ctx.get("domain_gate")
    if gate is None:
        return None
    try:
        if gate(host):
            return None
    except Exception:
        return None
    return {"status": "cancelled",
            "reason": f"domain gate not confirmed for {host}"}


def challenge_gate(dl, ws, ctx: dict, verify_timeout: float) -> dict | None:
    """Standard cloudflare-style wait AFTER a navigation. Returns
    verification_required result or None when the page is clean/cleared."""
    title = dl.evaluate(ws, "document.title", timeout=10)
    if not any(m in title.lower() for m in _CHALLENGE_MARKERS):
        return None
    if dl.wait_challenge_resolution(ws, verify_timeout):
        time.sleep(3)
        return None
    return {"status": "verification_required",
            "reason": f"challenge not cleared within {verify_timeout:.0f}s",
            "keep_chrome_open": True}


def click_js(selectors: list[str]) -> str:
    return ("(function(){var sels=%s;for(var i=0;i<sels.length;i++){"
            "var a=document.querySelector(sels[i]);"
            "if(a){a.click();return 'clicked:'+sels[i];}}"
            "return 'none';})()" % json_dumps(selectors))


# ---- template 1: direct click ----------------------------------------------

def click_flow(dl, ws, ctx, selectors: list[str], render_wait: float = 15.0,
               http_direct: bool = False,
               href_filter_js: str = "") -> dict:
    """Article-page link click saves directly (MDPI attachment endpoint /
    SAGE / AIAA button). No viewer, no pierce.

    http_direct=True first fetches the href over plain HTTP - only sane for
    OA attachment urls (MDPI); subscription content 403s without browser
    cookies (skill evidence: AIAA/SAGE need the logged-in session)."""
    _report(ctx, "解析页面下载链接…")
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait, href_filter_js)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link ({selectors}, {render_wait:.0f}s wait)"}
    if http_direct and href.startswith("http"):
        saved, why = dl.http_fetch_pdf(href, Path(ctx["download_dir"]))
        if saved:
            return {"status": "downloaded", "pdf_path": str(saved),
                    "via": "http-direct"}
    clicked = dl.evaluate(ws, click_js([sel]), timeout=15)
    if not clicked.startswith("clicked:"):
        return {"status": "no_pdf_link", "reason": f"click failed on {sel}"}
    pdf = wait_new_pdf(dl, ctx, ctx["download_timeout"])
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf), "via": f"click:{sel}"}
    return {"status": "error",
            "reason": "no new pdf before timeout (click_flow)"}


_CLICK_BUTTON_TMPL = (
    "(function(sels){"
    "for(var i=0;i<sels.length;i++){"
    "var el=document.querySelector(sels[i]);"
    "if(el && !el.disabled){el.click();return 'clicked:'+sels[i];}}"
    "return 'none';})(%s)"
)


def click_button_flow(dl, ws, ctx, selectors: list[str],
                      wait_s: float | None = None,
                      render_wait: float = 15.0) -> dict | None:
    """Click a <button> that downloads directly (no href), then wait for file.

    SAGE's toolbar button is exactly this shape:
      <button data-id="article-toolbar-pdf" aria-label="PDF">PDF</button>
    Clicking by selector is required - text matching also hits the "PDF"
    *tab* on the same page, which only switches tabs (2026-11-08 #347).
    Returns None when nothing was clicked, so callers can fall back.
    """
    _report(ctx, "点击 PDF 按钮…")
    js = _CLICK_BUTTON_TMPL % json_dumps(list(selectors))
    deadline = time.time() + render_wait
    clicked = ""
    while time.time() < deadline:
        try:
            res = dl.evaluate(ws, js, timeout=15)
        except Exception:
            res = "none"
        if str(res).startswith("clicked:"):
            clicked = str(res)[len("clicked:"):]
            break
        time.sleep(2)
    if not clicked:
        return None
    pdf = wait_new_pdf(dl, ctx,
                       wait_s if wait_s is not None
                       else ctx["download_timeout"])
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"click-button:{clicked}"}
    return None


# ---- template 2: chrome pdf viewer + shadow dom pierce ---------------------

def find_viewer_targets(dl, main_match: Callable[[str], bool],
                        viewer_wait: float = 120.0):
    """Poll /json/list for the pdf main target + viewer extension iframe.
    Copernicus serves 10-20MB pdfs over slow routes - the skills mandate
    120s polling, never a fixed sleep."""
    deadline = time.time() + viewer_wait
    while time.time() < deadline:
        targets = dl.list_targets()
        main = next((t for t in targets if main_match(t.get("url") or "")), None)
        ext = next((t for t in targets if PDF_EXT_MARKER in (t.get("url") or "")),
                   None)
        if main and ext:
            return main, ext
        time.sleep(3)
    return None, None


def pierce_save_and_click(dl, ews,
                          button_names=SAVE_BUTTON_NAMES,
                          attempts: int = 10) -> bool:
    """Closed shadow DOM -> the REAL save button (two id=save buttons exist;
    title 下载/Download disambiguates away the Google-Drive twin) -> synthetic
    mouse event at the box-model center. Runtime.evaluate cannot enter the
    closed shadow root - DOM.getDocument(pierce) is the only way (skill 坑).

    DISABLED buttons are skipped: the Polymer viewer keeps `save` disabled
    while the pdf body is still streaming in, and a disabled button still
    shows its click ripple - the false positive that cost us two live runs.
    Returns True only when a click was actually dispatched."""
    def is_enabled_save(name: str, a: dict) -> bool:
        return (name in button_names and a.get("id") == "save"
                and a.get("title") in ("下载", "Download")
                and "disabled" not in a)
    for _ in range(attempts):
        doc = dl.send(ews, "DOM.getDocument", {"depth": -1, "pierce": True},
                      timeout=30)
        btn = find_node(doc.get("root", {}), is_enabled_save)
        if btn:
            box = dl.send(ews, "DOM.getBoxModel", {"nodeId": btn["nodeId"]},
                          timeout=15)
            m = box["model"]["content"]
            x = (m[0] + m[4]) / 2 if len(m) >= 6 else m[0]
            y = (m[1] + m[5]) / 2 if len(m) >= 6 else m[1]
            for params in ({"type": "mouseMoved", "x": x, "y": max(1, y - 20)},
                           {"type": "mouseMoved", "x": x, "y": y},
                           {"type": "mousePressed", "x": x, "y": y,
                            "button": "left", "clickCount": 1},
                           {"type": "mouseReleased", "x": x, "y": y,
                            "button": "left", "clickCount": 1}):
                dl.send(ews, "Input.dispatchMouseEvent", params, timeout=10)
                time.sleep(0.2)
            return True
        time.sleep(3)
    return False


def viewer_flow(dl, ws, ctx, selectors: list[str], entry: str = "click",
                main_match: Callable[[str], bool] | None = None,
                viewer_wait: float = 120.0, download_wait: float = 330.0,
                button_names=SAVE_BUTTON_NAMES, render_wait: float = 30.0,
                before_navigate=None, http_direct_first: bool = True) -> dict:
    """Article page -> pdf url -> dedicated viewer page -> pierce & save.

    entry='navigate': Page.navigate to the pdf url (IOP mandate - its
    target=_blank link is popup-blocked under JS click).
    entry='click' (default): click the link in the page (kept for hosts whose
    pdf url only materializes through a click).
    before_navigate(dl, ws, ctx, href) may run extra gating (ScienceDirect
    signed-url discipline) and return a result to abort early.
    http_direct_first: if the href ends in .pdf, try a plain-HTTPS fetch
    FIRST. This is the battle-proven route for OA hosts (copernicus-direct
    2/2 in 2026-06; the viewer save click proved unreliable there), while for
    subscription hosts the magic-byte check rejects the 403/HTML body and the
    viewer path takes over - a few seconds lost, nothing else.
    """
    import websocket

    _report(ctx, "解析页面下载链接…")
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link ({selectors}, {render_wait:.0f}s)"}
    if before_navigate:
        early = before_navigate(dl, ws, ctx, href)
        if early:
            return early
    http_fail = ""
    tail = href.lower().split("?")[0].rstrip("/")
    if http_direct_first and (tail.endswith(".pdf") or tail.endswith("/pdf")):
        # /pdf without extension covers IOP's /article/{doi}/pdf (its direct
        # link needs the session/proxy but skips the whole viewer dance; on
        # no-permission it 404s and the magic-byte check falls back cleanly)
        if not href.startswith("http"):
            origin = dl.evaluate(ws, "location.origin", timeout=10)
            href_probe = origin + href
        else:
            href_probe = href
        _report(ctx, "HTTP 直链下载中(大文件可能要几分钟)…")
        saved, http_fail = dl.http_fetch_pdf(href_probe, Path(ctx["download_dir"]))
        if saved:
            return {"status": "downloaded", "pdf_path": str(saved),
                    "via": f"http-direct({sel})"}
    if entry == "navigate":
        if not href.startswith("http"):
            origin = dl.evaluate(ws, "location.origin", timeout=10)
            href = origin + href
        dl.navigate(ws, href, timeout=ctx["page_timeout"])
        # pdf domain may differ from the article domain -> honor the gate
        host = dl.evaluate(ws, "location.hostname", timeout=10)
        gated = maybe_gate(ctx, host)
        if gated:
            return gated
        bad = challenge_gate(dl, ws, ctx, ctx.get("verify_timeout", 180.0))
        if bad:
            return bad
        _report(ctx, "打开 PDF 页面，等待下载（大文件可能要几分钟）…")
        # FILE-CENTRIC wait: with the download prefs in place the pdf lands
        # straight in the chrome incoming dir, so poll for the FULL window.
        # The live failure (2026-09-15 #252) was the old 90s short window
        # timing out on an 18MB slow download, then dying again on the
        # viewer path (prefs mean the viewer never opens).
        pdf = wait_new_pdf(dl, ctx, download_wait)
        if pdf:
            return {"status": "downloaded", "pdf_path": str(pdf),
                    "via": f"pdf-direct-download({sel})"}
        # no file landed: prefs may be ignored on this build and the pdf may
        # be sitting in the viewer instead - fall through to the pierce flow
        _report(ctx, "尝试查看器保存按钮…")
    else:
        clicked = dl.evaluate(ws, click_js([sel]), timeout=15)
        if not clicked.startswith("clicked:"):
            return {"status": "no_pdf_link", "reason": f"click failed on {sel}"}
    main_match = main_match or (lambda u: ".pdf" in u.lower())
    main, ext = find_viewer_targets(dl, main_match, viewer_wait)
    if not (main and ext):
        return {"status": "error", "reason": "viewer targets not ready "
                f"(main={bool(main)}, ext={bool(ext)})"}
    time.sleep(3)  # skill: shadow DOM renders after the frames appear
    pws = websocket.create_connection(main["webSocketDebuggerUrl"], timeout=60,
                                      suppress_origin=True)
    ews = websocket.create_connection(ext["webSocketDebuggerUrl"], timeout=60,
                                      suppress_origin=True)
    try:
        # behavior BEFORE the click or Chrome pops a save-as dialog (MDPI 坑3);
        # route into the chrome incoming dir (some builds ignore this entirely
        # - the profile prefs set in CdpDownloader.start are the real fix)
        dl.send(pws, "Browser.setDownloadBehavior",
                {"behavior": "allow",
                 "downloadPath": str(ctx.get("chrome_download_dir")
                                     or ctx["download_dir"]),
                 "eventsEnabled": True}, timeout=10)
        # skill 坑2 (copernicus) / 坑7 (iop): a click can be a FALSE POSITIVE -
        # the button may exist yet not be interactive (viewer still rendering).
        # Click -> VERIFY a file appears within a short window -> retry.
        # Only after a verified-effective click (or exhausted retries) do the
        # long download_wait, so slow hosts still get their full window.
        clicked_any = False
        for attempt in range(10):
            if pierce_save_and_click(dl, ews, button_names, attempts=1):
                clicked_any = True
                pdf = wait_new_pdf(dl, ctx, 15)
                if pdf:
                    return {"status": "downloaded", "pdf_path": str(pdf),
                            "via": f"viewer:{sel}"}
            time.sleep(3)
        if clicked_any:
            pdf = wait_new_pdf(dl, ctx, download_wait)
            if pdf:
                return {"status": "downloaded", "pdf_path": str(pdf),
                        "via": f"viewer:{sel}"}
            return {"status": "error",
                    "reason": "save clicked (retries exhausted) but no pdf "
                              f"landed ({download_wait:.0f}s; "
                              f"http_direct_failed={http_fail[:120]})"}
        return {"status": "error",
                "reason": "save button not found/clickable in viewer "
                          "(shadow dom pierce)"}
    finally:
        for sock in (ews, pws):
            try:
                sock.close()
            except Exception:
                pass


# ---- template 3: redirect-token plain https (ASME) --------------------------

def token_bypass_flow(dl, ws, ctx, selectors: list[str], settle: float = 5.0,
                      render_wait: float = 15.0) -> dict:
    """Navigate to the pdf link, let silverchair redirect to the watermarked
    token url, then plain-HTTPS fetch it (ASME mandate: the viewer path
    TIMES OUT on this host - never route it through viewer_flow)."""
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link ({selectors})"}
    if not href.startswith("http"):
        origin = dl.evaluate(ws, "location.origin", timeout=10)
        href = origin + href
    _report(ctx, "跳转水印直链下载中(大文件可能要几分钟)…")
    dl.navigate(ws, href, timeout=ctx["page_timeout"])
    time.sleep(settle)
    # the navigate itself may already have triggered Chrome's own download
    # (always_open_pdf_externally prefs) - give it a head start
    pdf = wait_new_pdf(dl, ctx, 10)
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"chrome-direct:{sel}"}
    final = dl.evaluate(ws, "location.href", timeout=10)
    if not final.startswith("http"):
        return {"status": "error", "reason": f"no final url ({final[:80]})"}
    _report(ctx, "尝试直接拉取水印文件…")
    saved, why = dl.http_fetch_pdf(final, Path(ctx["download_dir"]))
    if saved:
        return {"status": "downloaded", "pdf_path": str(saved),
                "via": f"token-bypass:{sel}"}
    # requests has NO browser session: silverchair answers with an HTML
    # login page (not-a-pdf) while CHROME, with full context, downloads the
    # file just fine (live 2026-09-15: the user watched it land, we said
    # error). So before giving up, wait for Chrome's own download.
    _report(ctx, "等待浏览器完成下载…")
    pdf = wait_new_pdf(dl, ctx, 180)
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf),
                "via": f"chrome-direct:{sel}"}
    return {"status": "error",
            "reason": f"token fetch failed: {why}; chrome download also did "
                      f"not land within 180s"}
