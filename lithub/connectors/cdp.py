"""CDP (Chrome DevTools Protocol) download connector.

Design rules (from the phase-01 review):
- connects to a PAGE-level target websocket (browser-level /json/version ws
  does not accept Page.* commands);
- uses a FIXED, non-default user-data-dir (connectors.cdp.user_data_dir,
  e.g. data/cdp_profile2): that is where the publisher logins live, and
  Chrome 136+ refuses --remote-debugging-port on the real default profile
  dir anyway (verified live 2026-09-20 on Chrome 153). start() ATTACHES to
  that browser when it is already running - the human may be signed into a
  publisher or have just cleared a challenge in it - and stop() therefore
  must never close it;
- the flows work in a tab THEY borrowed (Target.createTarget) and return it
  at the end, so a tab the human is reading is never navigated
  (borrow/return rule, after Tencent/BrowserSkill);
- on Cloudflare/verification pages it WAITS for the human to complete the
  check in the opened window (polls up to `verify_timeout` seconds) instead
  of closing immediately;
- only accepts PDF files that appear NEWLY in the download dir (a snapshot of
  pre-existing files is taken before navigation), so stale files can not be
  mistaken for a fresh download;
- never bypasses paywalls/Cloudflare: verification is done by the human;
- NO generic fallback: a publisher without a strategy in cdp_publishers/
  answers status=unsupported_publisher with the DEV-FLOW instructions -
  publisher DOMs are too different to guess selectors at runtime.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from .. import pdfcheck
from .base import NotConfigured, RemoteError

try:
    import websocket  # websocket-client
except ImportError:  # pragma: no cover
    websocket = None

_CHALLENGE_MARKERS = ("just a moment", "verify you are human", "attention required",
                      "checking your browser", "请稍候", "security verification")

# Text/HTML fingerprints for the common human-verification vendors. Detection
# is used to PAUSE and ask the human; it never tries to solve or bypass.
# Catalog adapted from scrapfly/Antibot-Detector's rule ideas (there are 43
# anti-bot + 22 captcha detectors); only high-confidence, browser-visible
# signals are kept here. Cookies are deliberately NOT used: cf_clearance etc.
# persist after a challenge is solved and would pause every later page.
_CHALLENGE_TEXT = {
    "cloudflare": ("just a moment", "verify you are human",
                   "verifying you are human", "checking your browser",
                   "enable javascript and cookies", "attention required",
                   # ScienceDirect's Cloudflare interstitial (2026-11-09):
                   "are you a robot", "confirm you are a human",
                   "captcha challenge", "请验证您是真人",
                   "验证您是真人"),
    "imperva": ("request unsuccessful", "incapsula incident"),
    "datadome": ("please verify you are a human",),
    "perimeterx": ("press & hold",),
    "kasada": ("please stand by",),
    "radware": ("pardon our interruption", "radware captcha",
                "radware bot manager"),
    "awswaf": ("aws waf",),
    # Chinese verification wording is checked in the TITLE only (see
    # _challenge_kind): healthy CNKI article bodies mention 人机验证/安全验证
    # in ordinary prose (2026-11-09 false positive #749). The actual widgets
    # are detected by the PROBE selectors.
    "chinese": (),
}
# IMPORTANT: these are CHALLENGE-page signals, not "the site uses this vendor".
# Script/cookie presence alone is NOT enough: IOP loads Radware's perfdrive
# script on every normal article page (2026-11-09 false positive), DataDome/
# PerimeterX/Kasada scripts also ship on healthy pages. Only selectors that
# exist on the interstitial itself are listed here.
_CHALLENGE_HTML = {
    "cloudflare": ("cf-challenge", "__cf_chl_", "_cf_chl_opt"),
    "imperva": ("_incapsula_resource",),
    "datadome": ("captcha-delivery.com",),
    "perimeterx": ("px-captcha",),
    "awswaf": ("captcha.awswaf.com",),
    "kasada": (),
    "radware": (),
    "akamai": ("sec-cpt",),
    # Chinese CAPTCHA widgets are detected by the PROBE selectors below, not
    # by script substrings: CNKI pages load Tencent/Geetest scripts on healthy
    # article pages too (2026-11-09 false positive #749).
    "geetest": (),
    "shumei": (),
    "yidun": (),
    "tencent": (),
    "aliyun": (),
    "hcaptcha": ("hcaptcha.com",),
    "recaptcha": ("recaptcha/api", "g-recaptcha"),
}


class CdpDownloader:
    # 候选浏览器路径：配置里的 chrome_path 不存在时按平台自动探测。
    # Edge 可兜底（CdpDownloader 只依赖 CDP 协议，Edge 同样支持）。
    _FALLBACK_CHROMES = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]

    def __init__(self, chrome_path: str | None, user_data_dir: Path,
                 debug_port: int, proxy: str | None = None,
                 pac_url: str | None = None,
                 blocked_domains: list[str] | tuple[str, ...] | None = None,
                 doi_url_overrides: dict[str, str] | None = None):
        if not chrome_path:
            raise NotConfigured(
                "cdp",
                'set connectors.cdp.chrome_path in config/config.local.json '
                '(e.g. "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe")')
        if websocket is None:
            raise NotConfigured("cdp", "install websocket-client: pip install websocket-client")
        self.chrome_path = chrome_path
        self.user_data_dir = user_data_dir
        self.port = debug_port
        # optional http proxy (connectors.cdp.proxy) - IOP basically requires
        # one (30-60s loads / CAPTCHAs otherwise, per iop-cdp skill)
        self.proxy = (proxy or "").strip() or None
        # PAC(本服务提供):只有 connectors.cdp.proxy_domains 里的出版商走
        # 代理,其余直连 —— 机构权限多按 IP 给,走代理会丢权限(2026-09-20)
        self.pac_url = (pac_url or "").strip() or None
        # publishers the human has marked as "no PDF obtainable"
        # (connectors.cdp.unobtainable_domains): matched on the landing host
        # and short-circuited before any strategy runs.
        self.blocked_domains = tuple(
            str(d).strip().lower() for d in (blocked_domains or ())
            if str(d).strip())
        # DOI-prefix -> landing URL overrides (connectors.cdp.doi_url_overrides).
        # Some journals' DOI records are broken ("DOI Cannot Connect to
        # Server"), yet their own site serves the article. The template may
        # contain {doi}; matched case-insensitively by prefix.
        self.doi_url_overrides = {
            str(k).strip().lower(): str(v)
            for k, v in (doi_url_overrides or {}).items() if str(k).strip()}
        # Chrome-side downloads (viewer save button, click-triggered,
        # always-open-pdf-externally) land here regardless of the per-paper
        # dir; wait_new_pdf polls both.
        self.incoming_dir = self.user_data_dir.parent / (
            self.user_data_dir.name + "_incoming")
        self._proc: subprocess.Popen | None = None
        # 2026-09-20: the dedicated profile may already have a browser
        # running on it (the human logging into a publisher, or clearing a
        # challenge). Two consequences, handled in start()/stop()/_own_tab_ws():
        #   _attached - we attached to that running browser instead of
        #               spawning one -> stop() must NEVER close it;
        #   _tab_id   - the tab this downloader borrowed for its work, so a
        #               flow never navigates a tab the human is reading.
        self._attached = False
        self._tab_id: str | None = None

    def _prime_download_prefs(self) -> None:
        """Write download prefs into the profile BEFORE launch.

        Live finding (2026-09-01): this Chromium build answers
        Browser.setDownloadBehavior with {} but does NOT honor it - the
        viewer save click then pops a modal Save-As that nobody answers and
        no file ever lands. Profile prefs are the reliable way:
        prompt_for_download=false kills the dialog; always_open_pdf_externally
        makes pdf urls DOWNLOAD directly instead of opening the viewer,
        bypassing the whole fragile shadow-DOM save-button dance."""
        prefs_path = self.user_data_dir / "Default" / "Preferences"
        try:
            prefs = (json.loads(prefs_path.read_text("utf-8"))
                     if prefs_path.exists() else {})
        except Exception:
            prefs = {}
        d = prefs.setdefault("download", {})
        d["prompt_for_download"] = False
        d["default_directory"] = str(self.incoming_dir)
        prefs.setdefault("plugins", {})["always_open_pdf_externally"] = True
        prefs.setdefault("savefile", {})["default_directory"] = str(
            self.incoming_dir)
        prefs_path.parent.mkdir(parents=True, exist_ok=True)
        prefs_path.write_text(json.dumps(prefs), "utf-8")

    def _resolve_chrome(self) -> str:
        if Path(self.chrome_path).exists():
            return self.chrome_path
        for cand in self._FALLBACK_CHROMES:
            if Path(cand).exists():
                return cand
        return self.chrome_path  # 保持原样，让 Popen 报原始错误

    # ---- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        """Make sure there is a debuggable browser on self.port.

        ATTACH FIRST (2026-09-20): the profile may be the user's own browser
        and it may be running already. Then we ATTACH instead of spawning:
        a second chrome on the same --user-data-dir only hands its window to
        the running instance and exits, so the debug port would never open -
        and a fresh instance would not have the human's logins/verified
        challenges anyway, which is the entire point of using their profile.

        If the port is occupied by a browser that is NOT ours (different
        --user-data-dir, checked via Browser.getBrowserCommandLine), keep the
        2026-09-15 protection and bump to the next free port, so a download
        can never silently run in the wrong profile.
        """
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        self.incoming_dir.mkdir(parents=True, exist_ok=True)
        self._attached = False
        for _ in range(20):
            if self._is_our_browser(self.port):
                self._attached = True
                return
            if not self._port_alive(self.port):
                break                       # port free - ours to use
            self.port += 1                  # someone else's - try the next one
        else:
            raise RemoteError("no free debug port in 20 attempts")
        if self._profile_in_use():
            raise RemoteError(
                f"a chrome is already running on this profile "
                f"({self.user_data_dir}) without a debug port - close that "
                "window and retry (or attach to it by starting it through "
                "open_personal_chrome.py)")
        self._prime_download_prefs()
        args = [
            self._resolve_chrome(),
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.user_data_dir}",
            "--no-first-run", "--no-default-browser-check",
            # Chromium 111+ rejects DevTools WebSocket handshakes whose
            # Origin is not explicitly allowed (403 "Rejected an incoming
            # WebSocket connection"); websocket-client sends none/foreign
            "--remote-allow-origins=*",
            "--new-window", "about:blank",
        ]
        if self.pac_url:
            # PAC 决定"谁走代理":名单外一律直连。file:// 的 PAC 会被
            # Chrome 153 忽略,所以走本服务的 /proxy.pac(实测 2026-09-20)。
            args.append(f"--proxy-pac-url={self.pac_url}")
        elif self.proxy:
            # ⚠️ 这条分支会把"全部"流量交给代理。机构订阅按 IP 授权,一旦
            # 出版商被代理出国,页面会显示未订阅/无 PDF(2026-09-20 ASME;
            # 2026-11-08 SAGE cnpereading 再现)。main.py 永远传
            # pac_url=proxy_mod.pac_url(cfg) 正是为了避开这里。任何调试/
            # 探测脚本直接 new CdpDownloader 时,必须同样传 pac_url,
            # 或者干脆 proxy=None 直连——绝不允许只传 proxy 不传 pac。
            args.append(f"--proxy-server={self.proxy}")
        self._proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
        if not self._wait_for_http(timeout=20):
            raise RemoteError(
                "chrome did not expose the devtools endpoint in 20s - another "
                f"chrome is probably already using that profile "
                f"({self.user_data_dir}) without a debug port; close it (or "
                "the browser in question) and retry")

    def stop(self) -> None:
        self._close_own_tab()               # 归还借来的标签
        if self._attached:
            # 挂的是用户自己在用的浏览器:批处理结束了,人家的浏览没有
            # (2026-09-20) - 绝不关它,连窗口都不碰。
            self._attached = False
            return
        if self._proc:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
            self._proc = None

    @property
    def running(self) -> bool:
        if self._attached:
            return self._port_alive(self.port)
        return self._proc is not None and self._proc.poll() is None

    # ---- devtools helpers ----------------------------------------------------

    def _port_alive(self, port: int) -> bool:
        try:
            urllib.request.urlopen(
                f"http://127.0.0.1:{port}/json/version", timeout=1.5)
            return True
        except Exception:
            return False

    @staticmethod
    def _host_blocked(host: str, domains) -> bool:
        """True when the landing host is a human-marked unobtainable publisher.

        Dot-boundary suffix match (same rule as publisher DOMAINS), so
        'ingentaconnect.com' covers both www. and ince.publisher. hosts.
        """
        h = (host or "").lower()
        return any(h == d or h.endswith("." + d) for d in (domains or ()))

    @staticmethod
    def _site_unreachable(host: str, why: str = ""):
        """Result for Chrome's own network-error page, or None.

        Chrome reports the error page's host as 'chromewebdata' (only the
        scheme differs: chrome-error://). That is not a publisher: the site
        never opened (timeout/reset/DNS). It used to fall through to
        unsupported_publisher and told the user to WRITE A
        chromewebdata.py PLUGIN (live 2026-11-09, 10.1016/j.example...).
        """
        if (host or "").lower() != "chromewebdata":
            return None
        return {"status": "site_unreachable",
                "reason": "Chrome 没打开出版商站点（落地页是浏览器错误页"
                          f"{(': ' + why) if why else ''}）：网络/站点问题，"
                          "重试本篇或稍后再试即可，不需要写插件",
                "publisher_host": host}

    def _doi_url(self, doi: str) -> str:
        """Landing URL for a DOI, honouring connectors.cdp.doi_url_overrides.

        Some journals have broken doi.org records while their own site still
        serves the article (hkxb.buaa.edu.cn, 2026-11-08). Prefix match is
        case-insensitive; the template may contain {doi}.
        """
        d = (doi or "").strip()
        low = d.lower()
        for prefix, template in self.doi_url_overrides.items():
            if low.startswith(prefix):
                return template.replace("{doi}", d)
        return f"https://doi.org/{d}"

    @staticmethod
    def _canon(p: Path | str) -> str:
        """Case/path-normalised form for comparing --user-data-dir values
        (Windows is case-insensitive; Path.resolve() keeps the \\\\?\\ prefix)."""
        s = str(p)
        for pre in ("\\\\?\\UNC\\", "\\\\?\\"):
            if s.startswith(pre):
                s = s[len(pre):]
        return os.path.normcase(os.path.normpath(s))

    def _browser_call(self, method: str, params: dict | None = None,
                      timeout: float = 10.0) -> dict:
        """One command on the BROWSER-level websocket (Target.*/Browser.*).

        Page-level target sockets reject Target.*/Browser.* commands, so
        attaching, creating and closing tabs all go through here."""
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/json/version", timeout=5) as r:
            ws_url = json.loads(r.read())["webSocketDebuggerUrl"]
        ws = websocket.create_connection(ws_url, timeout=timeout,
                                         suppress_origin=True)
        try:
            return self._send(ws, method, params, timeout=timeout)
        finally:
            ws.close()

    def _chrome_cmdlines(self) -> list[tuple[int | None, str]] | None:
        """[(debug_port|None, user-data-dir)] of running chrome/msedge.

        Identity has to come from the OS, not from the protocol:
        Browser.getBrowserCommandLine answers -32000 "Command line not
        returned because --enable-automation not set." on Chrome 153
        (verified live 2026-09-20), so CDP cannot tell which profile a
        debuggable browser is using. Returns None when we cannot tell
        (non-Windows / no PowerShell) - callers then fall back to the plain
        port probe and never attach.

        Child processes (renderers/GPU) do not get --remote-debugging-port,
        so matching on it picks the browser process only."""
        if os.name != "nt":
            return None
        # PowerShell 输出走控制台代码页(中文机器是 GBK),所以强制 UTF-8 并
        # 用 replace 解码——否则 text=True 会在读取线程里炸,stdout 变成 None
        # (实测 2026-09-20)。
        ps = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_Process -Filter "
              "\"Name='chrome.exe' OR Name='msedge.exe'\" | "
              "Select-Object -ExpandProperty CommandLine")
        try:
            proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps],
                                  capture_output=True, timeout=20)
        except Exception:
            return None
        out = (proc.stdout or b"").decode("utf-8", "replace")
        rows: list[tuple[int | None, str]] = []
        for line in out.splitlines():
            if "--type=" in line:
                # renderer / gpu-process / utility child: it inherits
                # --user-data-dir but is NOT the browser, so counting it would
                # make _profile_in_use() fire on our own attached browser
                # (observed 2026-09-20).
                continue
            m_dir = (re.search(r'--user-data-dir="([^"]+)"', line)
                     or re.search(r"--user-data-dir=(.+?)(?=\s+--|$)", line))
            if not m_dir:
                continue
            m_port = re.search(r"--remote-debugging-port=(\d+)", line)
            rows.append((int(m_port.group(1)) if m_port else None,
                         m_dir.group(1)))
        return rows

    def _is_our_browser(self, port: int) -> bool:
        """Is the debuggable browser on `port` the one using OUR profile?

        Without this, attaching could drive a browser with the WRONG profile
        - the exact failure the port-bump guard was written for
        (live 2026-09-15)."""
        rows = self._chrome_cmdlines()
        if not rows:
            return False
        want = self._canon(self.user_data_dir)
        return any(p == port and self._canon(d) == want for p, d in rows)

    def _profile_in_use(self) -> bool:
        """A chrome is running on our profile but WITHOUT a debug port.

        Spawning then is useless (the new process hands the window to the
        running one and exits), so start() reports it instead of waiting 20s
        for a port that never opens."""
        rows = self._chrome_cmdlines()
        if not rows:
            return False
        want = self._canon(self.user_data_dir)
        return any(p is None and self._canon(d) == want for p, d in rows)

    def _create_tab(self, url: str = "about:blank") -> str | None:
        try:
            tid = self._browser_call("Target.createTarget",
                                     {"url": url}).get("targetId")
        except Exception:
            return None
        self._tab_id = tid or None
        return self._tab_id

    def _ws_for_target(self, target_id: str, timeout: float = 20.0) -> str | None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                for t in self._http_json("/json/list"):
                    if t.get("id") == target_id and t.get("webSocketDebuggerUrl"):
                        return t["webSocketDebuggerUrl"]
            except Exception:
                pass
            time.sleep(0.3)
        return None

    def _own_tab_ws(self, timeout: float = 20.0) -> str:
        """WebSocket of the tab THIS downloader owns (creating it if needed).

        Borrow/return rule (Tencent/BrowserSkill, adopted 2026-09-20): when
        attached to the user's own browser we must never navigate the tab
        they are reading - borrow our own, keep using it for the retries of
        the same paper (the human may have just solved a captcha in it), and
        give it back in stop()."""
        if self._tab_id:
            ws = self._ws_for_target(self._tab_id, timeout=3.0)
            if ws:
                return ws
            self._tab_id = None            # the human closed it - borrow anew
        if self._create_tab("about:blank"):
            ws = self._ws_for_target(self._tab_id, timeout)
            if ws:
                return ws
        return self._page_target_ws(timeout)      # spawn mode / no browser ws

    def _close_own_tab(self) -> None:
        tid, self._tab_id = self._tab_id, None
        if not tid:
            return
        try:
            self._browser_call("Target.closeTarget", {"targetId": tid}, timeout=5)
        except Exception:
            pass

    def _wait_for_http(self, timeout: int) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{self.port}/json/version", timeout=2)
                return True
            except Exception:
                time.sleep(0.5)
        return False

    def _http_json(self, path: str) -> object:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}{path}", timeout=5) as r:
            return json.loads(r.read())

    def _page_target_ws(self, timeout: float = 20.0) -> str:
        """WebSocket URL of a real PAGE target (not the browser-level one).

        Prefers the tab this downloader borrowed, so probes report OUR page
        rather than whatever the human happens to have in front (attached to
        their browser, 2026-09-20)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                targets = [t for t in self._http_json("/json/list")
                           if t.get("type") == "page" and not t.get("url", "").startswith("devtools")]
                if self._tab_id:
                    for t in targets:
                        if t.get("id") == self._tab_id:
                            return t["webSocketDebuggerUrl"]
                if targets:
                    return targets[0]["webSocketDebuggerUrl"]
            except Exception:
                pass
            time.sleep(0.5)
        raise RemoteError("no page target found in chrome")

    # ---- protocol ------------------------------------------------------------

    @staticmethod
    def _send(ws, method: str, params: dict | None = None,
              timeout: float = 60.0, msg_id: list | None = None) -> dict:
        mid = (msg_id[0] if msg_id else int(time.time() * 1000) % 10 ** 9)
        if msg_id:
            msg_id[0] += 1
        ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            msg = json.loads(ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RemoteError(f"cdp {method}: {msg['error']}")
                return msg.get("result", {})
        raise RemoteError(f"cdp {method}: timeout")

    @staticmethod
    def _evaluate(ws, js: str, timeout: float = 30.0) -> str:
        res = CdpDownloader._send(ws, "Runtime.evaluate",
                                  {"expression": js, "returnByValue": True},
                                  timeout=timeout)
        return (res.get("result") or {}).get("value") or ""

    # ---- main flow -----------------------------------------------------------

    @staticmethod
    def _challenge_kind(title: str, body: str, html: str) -> str:
        """Return the human-verification vendor fingerprint, or "".

        Reads title/body text and page HTML (iframes/scripts included). This
        only CLASSIFIES what the browser is looking at - the human still
        completes it in the open window. Live 2026-11-09: Cloudflare renders
        "Verify you are human" in the body while the title stays empty for a
        moment, so title-only detection missed it.
        """
        t = (title or "").lower()
        b = (body or "").lower()
        h = (html or "").lower()

        def text_hit(markers):
            return any(m in t or m in b for m in markers)

        def html_hit(markers):
            return any(m in h for m in markers)

        # Vendor-specific fingerprints first: AWS WAF / Kasada / generic
        # captcha pages can also contain Cloudflare-like "verify you are
        # human" wording, so classify by their own scripts/iframes before
        # falling back to the generic Cloudflare text.
        for kind in ("awswaf", "imperva", "datadome", "perimeterx", "kasada",
                     "radware", "akamai", "geetest", "shumei", "yidun",
                     "tencent", "aliyun", "hcaptcha", "recaptcha"):
            if (text_hit(_CHALLENGE_TEXT.get(kind, ()))
                    or html_hit(_CHALLENGE_HTML[kind])):
                return kind
        if (text_hit(_CHALLENGE_TEXT["cloudflare"])
                or html_hit(_CHALLENGE_HTML["cloudflare"])):
            return "cloudflare"
        if any(m in t for m in ("安全验证", "滑动验证", "请完成验证",
                                "人机验证")):
            return "chinese"
        return ""

    _PROBE_JS = (
        "(function(){var s=[];"
        # only objects that exist on the interstitial itself - vendor scripts
        # loaded by every normal page (turnstile/KPSDK/perfdrive/awswaf) are
        # intentionally NOT probed here (2026-11-09 IOP false positive).
        "if(window._cf_chl_opt)s.push('cloudflare');"
        "if(location.hostname.indexOf('validate.perfdrive.com')>=0)"
        "s.push('radware');"
        "if(document.querySelector('#px-captcha'))s.push('perimeterx');"
        # Chinese CAPTCHA widgets: require the actual challenge DOM, not the
        # vendor script (CNKI loads tcaptcha/geetest scripts on normal pages).
        "if(document.querySelector('#tcaptcha_iframe,iframe[src*=\"tcaptcha\"],"
        "#tcaptcha_container'))s.push('tencent');"
        "if(document.querySelector('.geetest_panel,.geetest_holder,#gt_box'))"
        "s.push('geetest');"
        "if(document.querySelector('iframe[src*=\"dun.163.com\"],.yidun_popup'))"
        "s.push('yidun');"
        "if(document.querySelector('iframe[src*=\"shumei\"],.shumei_captcha'))"
        "s.push('shumei');"
        "if(document.querySelector('#nc_1_wrapper,#nocaptcha'))s.push('aliyun');"
        "return s.join(',');})()"
    )

    def _page_challenge(self, ws) -> str:
        """Snapshot the current page and classify any human verification."""
        title = self._evaluate(ws, "document.title", timeout=10) or ""
        body = self._evaluate(
            ws, "(document.body?document.body.innerText:'').slice(0,4000)",
            timeout=10) or ""
        html = self._evaluate(
            ws, "document.documentElement.innerHTML.slice(0,120000)",
            timeout=10) or ""
        kind = self._challenge_kind(title, body, html)
        if kind:
            return kind
        # Structural probes adapted from Antibot-Detector's window/url rules:
        # Cloudflare keeps _cf_chl_opt + /cdn-cgi/challenge-platform/, even
        # when the visible wording is localized ("请稍候", "Are you a robot?").
        try:
            probe = self._evaluate(ws, self._PROBE_JS, timeout=10) or ""
        except Exception:
            probe = ""
        for vendor in ("cloudflare", "perimeterx", "kasada", "awswaf",
                       "tencent", "geetest", "yidun", "shumei", "aliyun",
                       "radware"):
            if vendor in probe:
                return vendor
        return ""

    def _wait_for_challenge_resolution(self, ws, verify_timeout: float,
                                       progress=None, kind: str = "") -> bool:
        """Give the human time to finish verification in the opened window.

        `progress` lets the batch panel say WHICH verification is waiting, so
        a long Cloudflare/interactive pause does not look like a hang.
        """
        deadline = time.time() + verify_timeout
        while time.time() < deadline:
            try:
                current = self._page_challenge(ws)
            except Exception:
                current = ""
            if not current:
                return True
            if progress:
                progress(f"等待 {current or kind} 人机验证完成…")
            time.sleep(5)
        return False

    # ---- publisher-flow primitives (used by cdp_publishers strategies) -----

    # redirector/challenge hops that are NEVER the final landing page:
    # treat them as "still in transit" no matter how long they sit still
    _HOP_HOSTS = ("doi.org", "dx.doi.org", "linkinghub.elsevier.org",
                  "validate.perfdrive.com")

    def wait_landing_stable(self, ws, tries: int = 25, gap: float = 2.0) -> str:
        """After Page.navigate(doi.org/...): wait until the browser lands on a
        REAL publisher host. doi.org hops through intermediates - IOP via
        validate.perfdrive.com (Radware challenge), old Elsevier DOIs via
        linkinghub.elsevier.org (a JS "Redirecting" page; live 2026-09-15
        #249: it was mistaken for the landing page -> bogus unsupported,
        and the later SD tab swap killed the socket mid-strategy).
        Landed = hostname resolves to a registered publisher strategy, or is
        stable AND not a known hop/challenge host."""
        from .cdp_publishers import collect
        prev = ""
        for _ in range(tries):
            host = self._evaluate(ws, "location.hostname", timeout=10) or ""
            h = host.lower()
            # Radware/IOP: validate.perfdrive.com IS the verification page.
            # Return immediately instead of treating it as an endless hop; the
            # caller's _page_challenge then pauses for the human.
            if h and ("perfdrive" in h or h.endswith(".perfdrive.com")):
                return host
            if h and any(h == x or h.endswith("." + x)
                         for x in self._HOP_HOSTS):
                try:
                    title = self._evaluate(ws, "document.title", timeout=5) or ""
                except Exception:
                    title = ""
                if self._challenge_kind(title, "", ""):
                    return host
            if h and not any(h == x or h.endswith("." + x)
                             for x in self._HOP_HOSTS):
                if collect().resolve(host) is not None:
                    return host
                if h == prev.lower():
                    return host
            prev = host
            time.sleep(gap)
        return self._evaluate(ws, "location.hostname", timeout=10) or prev

    def send(self, ws, method: str, params: dict | None = None,
             timeout: float = 60.0) -> dict:
        return self._send(ws, method, params, timeout=timeout)

    def evaluate(self, ws, js: str, timeout: float = 30.0) -> str:
        return self._evaluate(ws, js, timeout=timeout)

    def navigate(self, ws, url: str, timeout: float = 60.0) -> None:
        self._send(ws, "Page.navigate", {"url": url}, timeout=timeout)

    def list_targets(self) -> list:
        return self._http_json("/json/list")


    def wait_challenge_resolution(self, ws, verify_timeout: float) -> bool:
        return self._wait_for_challenge_resolution(ws, verify_timeout)

    @staticmethod
    def _is_fresh(path: Path, snap) -> bool:
        """True when `path` is OUR download rather than a leftover.

        `snap` maps name -> (mtime, size), captured right before the
        navigation. A name absent from it is new; a name that IS present is
        still new when its (mtime, size) changed - which is exactly what a
        same-named re-download looks like, since some Chrome builds
        overwrite in place instead of writing "name (1).pdf".
        A legacy set-of-names snapshot still works (name-not-in-set)."""
        try:
            st = path.stat()
        except OSError:
            return False
        if isinstance(snap, dict):
            prev = snap.get(path.name)
            return prev is None or (st.st_mtime, st.st_size) != prev
        return path.name not in snap

    def wait_new_pdf(self, pre_existing, download_dir: Path,
                     timeout: float, tick=None,
                     tick_every: float = 5.0) -> Path | None:
        """Poll for a NEW, complete pdf (>1KB, ignoring in-flight
        *.crdownload) in the per-paper dir AND the chrome incoming dir.
        While a NEW .crdownload is in flight the window EXTENDS - a slow
        download must never be abandoned seconds before it finishes
        (live #252: the file landed ~1 min after the window closed).

        Freshness goes through _is_fresh, NOT through the name alone:
        name-only matching made a same-named leftover block every later
        download of that paper until the window expired (live 2026-09-17,
        paper #278 - the pdf sat on disk the whole time while the UI stayed
        on "downloading").

        `tick` is called every `tick_every` seconds while waiting. The batch
        passes its progress callback here so a 跳过本篇/重试本篇 clicked
        during a long download is acted on within seconds - it used to be
        consumed only when the download window expired (2026-10-19 Wiley)."""
        dirs = [download_dir, self.incoming_dir]
        deadline = time.time() + timeout
        last_tick = 0.0
        while time.time() < deadline:
            if tick is not None and time.time() - last_tick >= tick_every:
                last_tick = time.time()
                tick()   # panel actions must unwind the wait, not be queued
            for d in dirs:
                try:
                    fresh = [p for p in d.glob("*.pdf")
                             if self._pdf_is_complete(p)
                             and self._is_fresh(p, pre_existing)]
                    if fresh:
                        return sorted(fresh)[0]
                    # any new in-flight download keeps the window alive
                    busy = [p for p in d.glob("*.crdownload")
                            if self._is_fresh(p, pre_existing)]
                except OSError:
                    continue
                if busy:
                    deadline = max(deadline, time.time() + 120)
            time.sleep(2)
        return None

    #: net-error code off Chrome's own error page (host "chromewebdata").
    #: The body text sits in the page's shadow DOM, so innerText may be
    #: empty - a missing code is fine, the host alone already tells us the
    #: site never opened.
    _BROWSER_ERR_JS = (
        "(function(){var t='';try{t=document.body?document.body.innerText:'';}"
        "catch(e){}var m=(t||'').match(/ERR_[A-Z0-9_]+/);return m?m[0]:'';})()")

    #: where the browser is, for the batch panel's status line. Deliberately
    #: just url+title: classifying a page ("this is a paywall") is the USER's
    #: job - they read the page and click 跳过本篇 if it is not obtainable
    #: (user, 2026-09-20: no automatic paywall detection, silent failure is
    #: fine, the human is the safety net)
    _PROBE_JS = "JSON.stringify({url: location.href, title: document.title})"

    def probe_page(self) -> dict:
        """Describe the page the dedicated Chrome is on right now.

        Opens its own connection to the page target (the flow closes its own
        socket when it returns). Never raises: a panel with less detail beats
        no panel."""
        import websocket
        out = {"url": "", "title": ""}
        try:
            ws = websocket.create_connection(self._page_target_ws(), timeout=15,
                                             suppress_origin=True)
        except Exception as e:
            return {**out, "error": f"{type(e).__name__}: {e}"}
        try:
            raw = self._evaluate(ws, self._PROBE_JS, timeout=15) or ""
            data = json.loads(raw) if raw.strip() else {}
            out.update({k: data.get(k, out[k]) for k in out})
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"
        finally:
            try:
                ws.close()
            except Exception:
                pass
        return out

    def http_fetch_pdf(self, url: str, download_dir: Path, **_ignored):
        """Instance wrapper over the magic-byte-verified plain HTTP fetch
        (requests follows the redirect chain by default, which ASME's
        watermark-token url relies on). Returns (path|None, reason)."""
        return self._http_fetch_pdf(url, download_dir)

    # ---- ScienceDirect flow moved to cdp_publishers/sciencedirect.py ------

    #: A page must cover this share of the record title's words to count as
    #: "this is the paper". 0.5 over a concatenation was too low: 40 pages of
    #: an unrelated paper still contained queue/batch/latency somewhere.
    DOC_TITLE_THRESHOLD = 0.8

    @staticmethod
    def _match_score(text: str, doi: str, title: str) -> float | None:
        """How well `text` matches this DOI/title; None when unjudgeable.

        1.0 when the DOI is printed on it. None for an empty text layer (a
        scanned page), for CJK body text (an English record title can never be
        compared against it, and CID-font Chinese is garbage), or when there
        are too few latin words to mean anything.
        """
        low = re.sub(r"\s+", " ", (text or "")).lower()
        if not low.strip():
            return None
        d = (doi or "").strip().lower()
        if d.startswith("10."):
            if d in low:
                return 1.0
            suffix = d.split("10.", 1)[1]
            if len(suffix) > 6 and suffix in low:
                return 1.0
        if re.search(r"[一-鿿぀-ヿ가-힯]", text):
            return None
        toks = [t for t in re.findall(r"[a-z0-9]+", (title or "").lower())
                if len(t) >= 4]
        if not toks or len(re.findall(r"[a-z]{2,}", low)) < 20:
            return None
        # WORD match, not substring: "mode" sits inside "Moderate", and
        # a substring test scored a wrong paper 2/4 on "Scheduling effects
        # on queueing delay".
        words = set(re.findall(r"[a-z0-9]+", low))
        return sum(1 for t in toks if t in words) / len(toks)

    @classmethod
    def _text_matches_document(cls, text: str, doi: str, title: str) -> bool:
        score = cls._match_score(text, doi, title)
        return score is None or score >= cls.DOC_TITLE_THRESHOLD

    def _pdf_matches_document(self, path: Path, doi: str,
                              title: str) -> bool:
        """Open the delivered pdf and check it is THIS paper's.

        Live 2026-11-09: three old Elsevier DOIs (10.1016/0000-0000(96)...,
        10.1016/0000-0000(95)..., 10.1016/S0000-0000(97)...) have no article
        page any more - ScienceDirect answers "sorry, not available" WITH A
        RECOMMENDATIONS CAROUSEL, and the strategy's `a[href*='pdfft']`
        selector downloaded a recommended paper instead (Example Engineering
        2020, JEQ 2021, JES 2022, Computers & Systems 2023). The batch called
        that "downloaded". Silence is the danger here, so the file is checked
        against the DOI/title before it may count.

        Scoring is PER PAGE, best page wins: a title page carries the whole
        title (1.0), while an unrelated paper only scatters a few of the words
        across its body - which a concatenation counted as a match.
        """
        try:
            import pymupdf
        except ImportError:      # no verifier available - never block
            return True
        try:
            with pymupdf.open(path) as doc:
                if doc.page_count == 0:
                    return False
                judged = False
                best = 0.0
                # a chapter of a book lives hundreds of pages deep, so scan a
                # generous window instead of the first few pages
                for i in range(min(60, doc.page_count)):
                    score = self._match_score(doc[i].get_text() or "",
                                              doi, title)
                    if score is None:
                        continue
                    judged = True
                    if score > best:
                        best = score
                    if best >= self.DOC_TITLE_THRESHOLD:
                        return True
        except Exception:
            return True          # unreadable here; the completeness check owns that
        return (not judged) or best >= self.DOC_TITLE_THRESHOLD

    @staticmethod
    def _pdf_is_complete(path: Path) -> bool:
        """True only for a FINISHED pdf — see lithub.pdfcheck for the rule
        and the library measurement behind it.

        A truncated download (aborted/ranged HTTP) still starts with %PDF
        and still clears the >1KB bar, so magic bytes alone pass it through
        as "downloaded" - then every MinerU conversion fails on it. Live
        2026-09-17: papers #277/#302 landed as 3,865-byte heads (302's own
        header declared `/Linearized 1 /L 3976851`, i.e. 3.8 MB) and were
        marked pdf_status=available. Presence of `%%EOF` was not enough
        either: both stubs carry a `startxref 0 %%EOF` 1.8-2.0 KB before
        EOF, so the trailer has to sit AT the end."""
        from .. import pdfcheck
        return pdfcheck.is_complete(path)

    @staticmethod
    def _http_fetch_pdf(url: str, download_dir: Path,
                        trust_env: bool = False) -> tuple[Path | None, str]:
        """Direct HTTP fetch for OA pdf urls (verified by magic bytes).
        Returns (path, failure_reason) — path is None on any failure so the
        caller can fall back to clicking; the reason must stay visible.

        trust_env=False is the default and what every publisher plugin gets:
        NEVER inherit HTTP(S)_PROXY from the environment, because institution
        access is granted by institutional IP, and a foreign exit makes OA /
        publisher endpoints answer HTML or the wrong page. Live 2026-11-08:
        J-STAGE returned non-PDF through the Clash env proxy, so the plugin
        fell back to clicking and waited out its window.
        The acquire chain passes the user's 「设置」 switch here: whether OA
        downloads honour the system / environment proxy is the user's call."""
        try:
            import requests
            sess = requests.Session()
            sess.trust_env = trust_env
            if trust_env:
                from ..proxy_env import startup_proxies
                sess.proxies.update(startup_proxies(url))
            with sess.get(url, stream=True, timeout=(15, 180),
                          headers={"User-Agent":
                                   "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                                   # some repositories/WAFs truncate the
                                   # response to 8 KB when transparent gzip is
                                   # negotiated (Carleton 2026-11-08)
                                   "Accept-Encoding": "identity"}
                          ) as r:
                r.raise_for_status()
                first = next(r.iter_content(8192), b"")
                if not first.startswith(b"%PDF"):
                    return None, f"not-a-pdf ({r.headers.get('content-type')})"
                name = url.rstrip("/").split("/")[-1].split("?")[0] or "paper.pdf"
                if not name.lower().endswith(".pdf"):
                    name += ".pdf"
                dst = download_dir / name
                n = 2
                while dst.exists():
                    dst = download_dir / f"{dst.stem}-{n}{dst.suffix}"
                    n += 1
                with dst.open("wb") as f:
                    f.write(first)
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
            if CdpDownloader._pdf_is_complete(dst):
                return dst, ""
            why = pdfcheck.describe(dst)
            try:
                dst.unlink()        # never leave a truncated file behind
            except OSError:
                pass
            return None, f"incomplete-pdf ({why})"
        except Exception as e:
            return None, f"{type(e).__name__}: {str(e)[:120]}"

    def download_via_doi(self, doi: str, download_dir: Path,
                         page_timeout: float = 60.0,
                         verify_timeout: float = 300.0,
                         domain_gate=None,
                         download_timeout: float = 480.0,
                         progress=None,
                         expect_title: str = "") -> dict:
        """Open the DOI landing page, click ViewPDF, wait for a NEW pdf file.

        `progress(stage)` — optional callback; the batch worker passes one so
        the UI shows the per-paper stage live instead of appearing stuck
        (2026-09-15 user report: a slow publisher looked like a hang).

        `download_timeout` — how long to wait for the pdf file to land
        (default 480s; user report 2026-09-15: a download declared FAILED at
        the old 330s timeout finished right after - human downloads in
        progress need the extra 1-2 minutes of grace).

        Returns {status, reason, pdf_path?} with status:
          downloaded | verification_required | no_pdf_link | error | cancelled
        On verification_required the dedicated Chrome is left RUNNING so the
        user can complete the check; the caller retries afterwards.
        """
        download_dir.mkdir(parents=True, exist_ok=True)
        url = self._doi_url(doi)
        ws = websocket.create_connection(
            self._own_tab_ws(), timeout=page_timeout,
            suppress_origin=True)   # DevTools rejects foreign Origin headers
        try:
            self._send(ws, "Page.enable")
            # publisher skills (mdpi-cdp / sciencedirect-cdp / copernicus-cdp)
            # all mandate BROWSER-level allow + eventsEnabled; page-level
            # Page.setDownloadBehavior is deprecated and stalls on new builds
            try:
                self._send(ws, "Browser.setDownloadBehavior",
                           {"behavior": "allow",
                            "downloadPath": str(download_dir),
                            "eventsEnabled": True},
                           timeout=10)
            except RemoteError:
                try:  # very old builds only know the page-level variant
                    self._send(ws, "Page.setDownloadBehavior",
                               {"behavior": "allow",
                                "downloadPath": str(download_dir)},
                               timeout=10)
                except RemoteError:
                    pass

            # snapshot existing files: only NEW pdfs count as our download.
            # Keyed name -> (mtime, size) so a same-named file that gets
            # re-downloaded over a stale leftover still counts as fresh
            # (live 2026-09-17 #278: name-only matching deadlocked).
            pre_existing: dict[str, tuple[float, int]] = {}
            for d in (download_dir, self.incoming_dir):
                try:
                    for p in d.iterdir():
                        if p.is_file():
                            st = p.stat()
                            pre_existing[p.name] = (st.st_mtime, st.st_size)
                except OSError:
                    pass

            self._send(ws, "Page.navigate", {"url": url}, timeout=page_timeout)
            if progress:
                progress("打开出版商页面…")
            time.sleep(8)  # landing page load
            # doi.org is only a redirector: wait until the browser actually
            # landed on a STABLE publisher host (live test: hops through
            # validate.perfdrive.com or a redirect-in-flight "doi.org" host
            # used to be gated/resolved and every selector then searched the
            # wrong page).
            host = self.wait_landing_stable(ws)

            # Chrome's own network-error page reports its host as
            # "chromewebdata" (only the scheme chrome-error:// differs). That
            # is NOT a publisher: it means the site did not open at all
            # (timeout / reset / DNS), e.g. 10.1016/j.example... on
            # 2026-11-09. It used to fall through to unsupported_publisher and
            # tell the user to WRITE A chromewebdata.py PLUGIN.
            if (host or "").lower() == "chromewebdata":
                why = ""
                try:
                    why = self._evaluate(ws, self._BROWSER_ERR_JS,
                                         timeout=10) or ""
                except Exception:
                    why = ""
                return self._site_unreachable(host, why)

            # human-marked unobtainable publishers: no strategy, no gate, no
            # wait. This is an explicit config decision, not automatic
            # paywall detection (see connectors.cdp.unobtainable_domains).
            if self._host_blocked(host, self.blocked_domains):
                return {"status": "publisher_blocked",
                        "reason": f"publisher '{host}' is marked unobtainable "
                                  "(connectors.cdp.unobtainable_domains)",
                        "publisher_host": host}

            # resolve the publisher BEFORE gating: an unlisted publisher must
            # be skipped INSTANTLY (no human gate, no challenge wait) - the
            # user explicitly does not want to confirm sites we cannot
            # download from anyway (morressier lesson, 2026-09-15).
            from .cdp_publishers import collect
            strategy = collect().resolve(host) if host else None
            if strategy is None:
                # NO generic fallback on purpose: every publisher's DOM is
                # its own, guessy selectors only ever produced wrong/zero
                # downloads. Adding one = DEVELOPMENT flow: parse the site,
                # add cdp_publishers/<name>.py, test, restart.
                return {"status": "unsupported_publisher",
                        "reason": f"publisher '{host}' has no dedicated "
                                  "downloader - skipped. DEV FLOW to add it: "
                                  "parse the article-page HTML, add "
                                  "lithub/connectors/cdp_publishers/"
                                  f"{(host or 'new').split('.')[0]}.py "
                                  "(NAME/DOMAINS/run + a flow template), "
                                  "test, restart the server.",
                        "publisher_host": host}

            if domain_gate is not None:
                host = self._evaluate(ws, "location.hostname", timeout=10)
                if host and not domain_gate(host):
                    return {"status": "cancelled",
                            "reason": f"domain gate not confirmed for {host} "
                                      "(timed out or skipped)"}
            kind = self._page_challenge(ws)
            if kind:
                if progress:
                    progress(f"检测到 {kind} 人机验证，请在 Chrome 窗口完成…")
                resolved = self._wait_for_challenge_resolution(
                    ws, verify_timeout, progress=progress, kind=kind)
                if not resolved:
                    return {"status": "verification_required",
                            "reason": f"{kind} verification not completed within "
                                      f"{verify_timeout:.0f}s; the dedicated Chrome "
                                      "window stays open - finish it there and "
                                      "retry this download",
                            "keep_chrome_open": True}
                time.sleep(3)

            ctx = {"download_dir": download_dir,
                   "chrome_download_dir": self.incoming_dir,
                   "page_timeout": page_timeout,
                   "verify_timeout": verify_timeout,
                   "domain_gate": domain_gate,
                   "download_timeout": download_timeout,
                   "pre_existing": pre_existing, "doi": doi,
                   "report": progress}
            try:
                out = strategy.run(self, ws, ctx)
            except (OSError, websocket.WebSocketException) as e:
                # the tab's renderer can be swapped or crash mid-flow
                # (live #249: WinError 10053 inside the SD strategy right
                # after the human cleared a challenge). Reconnect to the
                # (new) page target and retry the strategy ONCE.
                if progress:
                    progress("浏览器连接中断，重连重试…")
                try:
                    ws.close()
                except Exception:
                    pass
                ws = websocket.create_connection(
                    self._own_tab_ws(), timeout=page_timeout,
                    suppress_origin=True)
                self._send(ws, "Page.enable")
                self._send(ws, "Browser.setDownloadBehavior",
                           {"behavior": "allow",
                            "downloadPath": str(download_dir),
                            "eventsEnabled": True}, timeout=10)
                out = strategy.run(self, ws, ctx)
            if out.get("status") == "downloaded":
                out["via"] = f"{strategy.name}({out.get('via', '?')})"
                got = out.get("pdf_path")
                if got and not self._pdf_matches_document(
                        Path(got), doi, expect_title):
                    # A "downloaded" file that is a DIFFERENT paper must never
                    # reach the library (2026-11-09: an unavailable Elsevier
                    # article's recommendation carousel supplied three).
                    return {"status": "wrong_document",
                            "pdf_path": str(got),
                            "publisher_host": host,
                            "reason": "下载到的 PDF 内容与这篇的 DOI/题名对不上"
                                      "（多半落到出版商“文章不存在”页上的推荐文献）："
                                      f"{Path(got).name}"}
            elif out.get("status") != "verification_required":
                # The challenge can also appear AFTER landing, e.g. when the
                # article page redirects to a Cloudflare interstitial or the
                # PDF click triggers it. Re-check once so the batch pauses with
                # a human-readable reason instead of a generic failure.
                late = self._page_challenge(ws)
                if late:
                    return {"status": "verification_required",
                            "reason": f"{late} verification appeared during the "
                                      "download; finish it in the Chrome window "
                                      "and retry this paper",
                            "keep_chrome_open": True}
            return out
        finally:
            ws.close()


def pdf_matches_document(path: Path, doi: str, title: str) -> bool:
    """Module-level "is this THE paper" check for callers that have no
    downloader: lithub/acquire/runner.py gates EVERY acquisition chain with it,
    so a file fetched over plain HTTP is held to the same rule as one delivered
    by a publisher plugin. Same logic as CdpDownloader._pdf_matches_document."""
    return CdpDownloader._pdf_matches_document(CdpDownloader, path, doi, title)
