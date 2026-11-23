# CDP 出版社插件接口 实施计划

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 把 9 家实战验证过的出版社 CDP 下载策略迁移进 LiteratureHub，做成"加一个文件即可新增出版社"的插件接口，并用真实 DOI 逐家实测（人机验证由用户配合）。

**Architecture:** `cdp.py` 收缩为 Chrome 生命周期 + 协议原语 + 通用兜底流程；新增
`lithub/connectors/cdp_publishers/` 包，每出版社一个策略文件（元数据 name/domains +
`run(dl, ws, ctx)`），`_base.py` 提供三个共享流程模板（直接点击 / 查看器穿透 / token 旁路）
与注册表。`download_via_doi` 按域名解析策略，未命中走原通用流程，行为不回退。

**Tech Stack:** Python 3.10+ / FastAPI（已有）/ websocket-client（已有）/ pytest（已有）。
设计全文见同目录 `2026-09-01-cdp-publisher-plugins-design.md`。

**约定：** 本项目无 git（共享盘），每个任务以"测试/验证命令通过"为完成标志，不设 commit 步骤。
所有命令在 `<库根>` 下执行。
项目运行中服务端口 8765；数据库 `data/library.db`；CDP 专用 Chrome
`<Chrome 路径>`。

---

## 阶段 A：冒烟测试（重构前基线）

### Task A1: 服务健康与测试素材准备

**Files:** 无改动；只读检查。

**Step 1:** 启动服务（若未运行）
```bash
powershell -NoProfile -Command "try{Invoke-WebRequest -UseBasicParsing -Uri http://127.0.0.1:8765/api/stats -TimeoutSec 2|Out-Null; 'RUNNING'}catch{'DOWN'}"
# DOWN 则：
start "LiteratureHub" cmd /c "cd /d <库根> && python -m uvicorn lithub.main:app --host 127.0.0.1 --port 8765"
```
预期：`/api/stats` 200。

**Step 2:** 找冒烟测试素材（MDPI 或 Copernicus、kind=article、无 PDF、有 DOI）
```bash
python -X utf8 -c "
import sqlite3, json
conn = sqlite3.connect('data/library.db'); conn.row_factory = sqlite3.Row
rows = conn.execute(\"select p.id, p.title, p.doi, p.kind, p.pdf_status from papers p where p.pdf_status!='available' and p.doi!='' and (p.doi like '%10.3390%' or p.doi like '%10.5194%') limit 10\").fetchall()
print(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=1))
"
```
预期：≥1 行候选。若无候选，改用 `INSERT` 造一篇测试文章（DOI 用
`10.5194/xxx-10-0000-2025`，title=`[cdp-smoke] Copernicus test`，kind=`article`，
folder=`smoke-cdp`），测完删除。

### Task A2: 批量 CDP 端到端冒烟（OA 篇，预计无需人工验证）

**Files:** 无改动。

**Step 1:** 发起批量（paper_id 用 A1 结果）
```bash
curl -s -X POST http://127.0.0.1:8765/api/cdp/batch -H "Content-Type: application/json" -d "{\"paper_ids\": [<PID>]}"
```
预期：返回 `batch_id`、`eligible=[<PID>]`。

**Step 2:** 轮询进度；domain gate 首访必停 → `pending_domain` 出现即 confirm
```bash
curl -s http://127.0.0.1:8765/api/cdp/batch/<BID>/progress
curl -s -X POST http://127.0.0.1:8765/api/cdp/batch/<BID>/confirm-domain -H "Content-Type: application/json" -d "{\"domain\": \"<pending_domain>\", \"ok\": true}"
```
预期：OA 站无挑战，1-5 分钟内 `items[<PID>]=downloaded`（Copernicus 慢，最长 330s+）。
若出现真人挑战 → **提醒用户**到 Chrome 窗口完成验证后再 confirm。

**Step 3:** 验证落库与文件
```bash
python -X utf8 -c "/* 查 papers.pdf_status 与 files 表该 PID 的 pdf 行 */"
```
预期：`pdf_status=available`；记录 via/耗时到实测表 `docs/plans/cdp-live-test-2026-09.md`。

（基线失败也要记录失败原因 —— 这是重构的对照。）

---

## 阶段 B：插件接口与策略迁移

### Task B1: 注册表 + 策略契约（TDD）

**Files:**
- Create: `lithub/connectors/cdp_publishers/__init__.py`
- Create: `lithub/connectors/cdp_publishers/_base.py`
- Test: `tests/test_cdp_publishers.py`

**Step 1: 写失败测试**
```python
"""Publisher registry: domain suffix resolution and auto-discovery."""
from lithub.connectors.cdp_publishers._base import PublisherRegistry, make_strategy


def test_register_and_exact_resolve():
    r = PublisherRegistry()
    s = make_strategy("mdpi", ("mdpi.com",), lambda dl, ws, ctx: {"status": "x"})
    r.register(s)
    assert r.resolve("www.mdpi.com") is s
    assert r.resolve("mdpi.com") is s


def test_subdomain_and_miss():
    r = PublisherRegistry()
    r.register(make_strategy("iop", ("iopscience.iop.org",), lambda *a: {}))
    assert r.resolve("iopscience.iop.org") is not None
    assert r.resolve("aip.org") is None          # miss -> generic fallback
    assert r.resolve("evil-iopscience.iop.org") is None  # suffix must be dot-bounded


def test_first_match_wins():
    r = PublisherRegistry()
    s1 = make_strategy("sciencedirect", ("sciencedirect.com",), lambda *a: {})
    r.register(s1)
    r.register(make_strategy("elsevier-catchall", ("sciencedirect.com",), lambda *a: {}))
    assert r.resolve("www.sciencedirect.com") is s1
```

**Step 2:** `pytest tests/test_cdp_publishers.py -v` → 预期 FAIL（模块不存在）。

**Step 3: 最小实现 `cdp_publishers/__init__.py`**
```python
"""Publisher strategy package.

Adding a publisher = drop one module here. A module defines:

    NAME = "iop"
    DOMAINS = ("iopscience.iop.org",)
    def run(dl, ws, ctx) -> dict: ...

`run` returns the same dict contract as CdpDownloader.download_via_doi:
{status, reason?, pdf_path?, via?} with status in
downloaded | verification_required | no_pdf_link | error | cancelled.
Auto-discovered by collect(); import side effects are intentionally local.
"""
from __future__ import annotations

from . import _base
from ._base import PublisherRegistry

registry = PublisherRegistry()


def collect() -> PublisherRegistry:
    """Import every sibling module (except _base/_*) and register strategies."""
    import importlib
    import pkgutil

    for m in pkgutil.iter_modules(__path__):
        if m.name.startswith("_"):
            continue
        mod = importlib.import_module(f"{__name__}.{m.name}")
        if hasattr(mod, "DOMAINS"):
            registry.register(_base.make_strategy(
                mod.NAME, tuple(mod.DOMAINS), mod.run))
    return registry
```

**Step 4: `_base.py`（注册表 + 策略工厂；流程模板在 B2 补充）**
```python
"""Strategy contract, registry and shared flow templates.

Templates encapsulate the battle-tested flows from skills/cdp-skills:
  click_flow        - article-page selector click downloads directly (MDPI/SAGE/AIAA)
  viewer_flow       - pdf lands in Chrome's viewer; pierce closed shadow DOM and
                      click the real save button (AIP/Copernicus/IOP/Springer/SD)
  token_bypass_flow - read the final redirected url, plain-HTTPS fetch (ASME)
"""
from __future__ import annotations

from typing import Callable

RunFn = Callable[..., dict]


class PublisherStrategy:
    def __init__(self, name: str, domains: tuple[str, ...], run: RunFn):
        self.name, self.domains, self.run = name, domains, run

    def matches(self, host: str) -> bool:
        h = (host or "").lower()
        return any(h == d or h.endswith("." + d) for d in self.domains)


def make_strategy(name: str, domains, run: RunFn) -> PublisherStrategy:
    return PublisherStrategy(name, tuple(domains), run)


class PublisherRegistry:
    def __init__(self) -> None:
        self._strategies: list[PublisherStrategy] = []

    def register(self, s: PublisherStrategy) -> None:
        self._strategies.append(s)

    def resolve(self, host: str) -> PublisherStrategy | None:
        return next((s for s in self._strategies if s.matches(host)), None)
```

**Step 5:** `pytest tests/test_cdp_publishers.py -v` → PASS。

### Task B2: 三个流程模板（复用 skill 实战坑位处理）

**Files:**
- Modify: `lithub/connectors/cdp_publishers/_base.py`（追加模板函数）
- Test: `tests/test_cdp_publishers.py`（追加）

**Step 1: 失败测试**（用 FakeDL 桩掉 CDP 原语，验证模板编排逻辑）
```python
class FakeDL:
    """Stubs the CdpDownloader primitives a flow template may call."""
    def __init__(self, hrefs=None, titles=("",), new_pdf="x.pdf"):
        self.hrefs = hrefs or []
        self.titles = list(titles)
        self.new_pdf = new_pdf
        self.clicks = []
    def evaluate(self, ws, js, timeout=30): return self.hrefs.pop(0) if self.hrefs else ""
    def wait_challenge_resolution(self, ws, t): return True
    def click_first(self, ws, selectors):  # thin wrapper used by click_flow
        self.clicks.append(selectors[0] if selectors else None); return True
    def wait_new_pdf(self, pre, timeout): return self.new_pdf and __import__("pathlib").Path(self.new_pdf)


def test_click_flow_reports_no_link():
    from lithub.connectors.cdp_publishers._base import click_flow
    dl = FakeDL(hrefs=[""])
    out = click_flow(dl, None, {"download_dir": None, "pre_existing": set()}, selectors=["a.b"])
    assert out["status"] == "no_pdf_link"
```

**Step 2:** 跑测试 → FAIL。

**Step 3: 实现**（追加到 `_base.py`；签名对齐 cdp.py 现有原语）
```python
import time
from pathlib import Path

_CHALLENGE_MARKERS = ("just a moment", "verify you are human", "attention required",
                      "checking your browser", "请稍候", "security verification")


def resolve_pdf_href(dl, ws, selectors: list[str], render_wait: float = 15.0) -> str:
    """Poll for the first selector that yields an href (skill: SPA renders late)."""
    js = ("(function(){var sels=" + repr(selectors).replace("'", '"') + ";"
          "for(var i=0;i<sels.length;i++){var a=document.querySelector(sels[i]);"
          "if(a){return (a.href||a.getAttribute('href')||'')+'\\n'+sels[i];}}"
          "return '';})()")
    deadline = time.time() + render_wait
    while time.time() < deadline:
        out = dl.evaluate(ws, js, timeout=15) or ""
        if out.strip():
            href, _, sel = out.partition("\n")
            return href, sel
        time.sleep(3)
    return "", ""


def click_flow(dl, ws, ctx, selectors: list[str], render_wait: float = 15.0,
               http_direct: bool = True) -> dict:
    """Template 1: direct click downloads (MDPI/SAGE/AIAA). OA direct-HTTP first."""
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait)
    if not href:
        return {"status": "no_pdf_link",
                "reason": f"no pdf link (selectors={selectors})"}
    if http_direct and href.startswith("http"):
        saved, why = dl.http_fetch_pdf(href, Path(ctx["download_dir"]))
        if saved:
            return {"status": "downloaded", "pdf_path": str(saved),
                    "via": "http-direct"}
    clicked = dl.evaluate(ws, "(function(){var a=document.querySelector(%r);"
                          "if(a){a.click();return 1}return 0})()" % sel, timeout=15)
    if not clicked:
        return {"status": "no_pdf_link", "reason": f"click failed on {sel}"}
    pdf = dl.wait_new_pdf(ctx["pre_existing"], ctx["download_timeout"])
    if pdf:
        return {"status": "downloaded", "pdf_path": str(pdf), "via": f"click:{sel}"}
    return {"status": "error", "reason": "no new pdf before timeout (click_flow)"}


def find_viewer_targets(dl, main_match, viewer_wait: float = 120.0):
    """Poll /json/list for the pdf main target + the viewer extension iframe."""
    import json as _json
    ext_marker = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai"
    deadline = time.time() + viewer_wait
    while time.time() < deadline:
        targets = dl.list_targets()
        main = next((t for t in targets if main_match(t.get("url") or "")), None)
        ext = next((t for t in targets if ext_marker in (t.get("url") or "")), None)
        if main and ext:
            return main, ext
        time.sleep(3)
    return None, None


def pierce_save_button_and_click(dl, ews, button_names=("CR-ICON-BUTTON",
                                                     "cr-icon-button")) -> bool:
    """Closed shadow DOM pierce -> the real save button (title disambiguates the
    Google-Drive twin) -> synthetic mouse click. Returns clicked or not."""
    from .cdp_find import find_node  # moved verbatim from cdp.py _find_node
    import time as _t
    for _ in range(10):
        doc = dl.send(ews, "DOM.getDocument", {"depth": -1, "pierce": True}, timeout=30)
        btn = find_node(doc.get("root", {}),
                        lambda n, a: n in button_names and a.get("id") == "save"
                        and a.get("title") in ("下载", "Download"))
        if btn:
            box = dl.send(ews, "DOM.getBoxModel", {"nodeId": btn["nodeId"]}, timeout=15)
            m = box["model"]["content"]
            x = (m[0] + m[4]) / 2 if len(m) >= 6 else m[0]
            y = (m[1] + m[5]) / 2 if len(m) >= 6 else m[1]
            for params in ({"type": "mouseMoved", "x": x, "y": max(1, y - 20)},
                           {"type": "mouseMoved", "x": x, "y": y},
                           {"type": "mousePressed", "x": x, "y": y, "button": "left",
                            "clickCount": 1},
                           {"type": "mouseReleased", "x": x, "y": y, "button": "left",
                            "clickCount": 1}):
                dl.send(ews, "Input.dispatchMouseEvent", params, timeout=10)
                _t.sleep(0.2)
            return True
        _t.sleep(3)
    return False


def viewer_flow(dl, ws, ctx, selectors: list[str], entry: str = "click",
                main_match: Callable[[str], bool] | None = None,
                viewer_wait: float = 120.0, download_wait: float = 330.0,
                button_names=("CR-ICON-BUTTON", "cr-icon-button"),
                before_navigate=None) -> dict:
    """Template 2: article page -> pdf url -> Chrome viewer -> pierce & save."""
    import websocket as _ws_mod
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait=30)
    if not href:
        return {"status": "no_pdf_link", "reason": f"no pdf link ({selectors})"}
    if entry == "navigate" or not href.startswith("http"):
        base = dl.evaluate(ws, "location.origin", timeout=10)
        href = href if href.startswith("http") else base + href
    if before_navigate:
        gate = before_navigate(dl, ws, ctx, href)
        if gate:
            return gate
    dl.navigate(ws, href, timeout=ctx["page_timeout"])
    main_match = main_match or (lambda u: ".pdf" in u.lower())
    main, ext = find_viewer_targets(dl, main_match, viewer_wait)
    if not (main and ext):
        return {"status": "error", "reason": "viewer targets not ready "
                f"(main={bool(main)}, ext={bool(ext)})"}
    time.sleep(3)  # skill 坑: shadow DOM renders late
    pws = _ws_mod.create_connection(main["webSocketDebuggerUrl"], timeout=60,
                                    suppress_origin=True)
    ews = _ws_mod.create_connection(ext["webSocketDebuggerUrl"], timeout=60,
                                    suppress_origin=True)
    try:
        dl.send(pws, "Browser.setDownloadBehavior",
                {"behavior": "allow", "downloadPath": str(ctx["download_dir"]),
                 "eventsEnabled": True}, timeout=10)
        for attempt in range(10):
            if pierce_save_button_and_click(dl, ews, button_names):
                pdf = dl.wait_new_pdf(ctx["pre_existing"], download_wait)
                if pdf:
                    return {"status": "downloaded", "pdf_path": str(pdf),
                            "via": f"viewer:{sel}"}
                return {"status": "error", "reason": "clicked but no pdf landed"}
        return {"status": "error", "reason": "save button not clickable in viewer"}
    finally:
        for sock in (ews, pws):
            try:
                sock.close()
            except Exception:
                pass


def token_bypass_flow(dl, ws, ctx, selectors: list[str], settle: float = 5.0) -> dict:
    """Template 3 (ASME): navigate to pdf link, read FINAL redirected url
    (watermark token), close nothing here - plain HTTPS fetch with full redirect
    chain. NEVER use the viewer path here (skill Issue1: it times out)."""
    import urllib.request
    href, sel = resolve_pdf_href(dl, ws, selectors, render_wait=15)
    if not href:
        return {"status": "no_pdf_link", "reason": "no pdf link (asme)"}
    dl.navigate(ws, href, timeout=ctx["page_timeout"])
    time.sleep(settle)
    final = dl.evaluate(ws, "location.href", timeout=10)
    if not final.startswith("http"):
        return {"status": "error", "reason": f"no final url ({final[:80]})"}
    saved, why = dl.http_fetch_pdf_verified(final, Path(ctx["download_dir"]),
                                            follow_all=True)
    if saved:
        return {"status": "downloaded", "pdf_path": str(saved),
                "via": "token-bypass"}
    return {"status": "error", "reason": f"token fetch failed: {why}"}
```

**Step 4:** `pytest tests/test_cdp_publishers.py -v` → PASS。
（FakeDL 需按实现补 `list_targets/navigate/send/wait_new_pdf/http_fetch_pdf*` 桩。）

### Task B3: CdpDownloader 暴露策略原语 + 接入注册表

**Files:**
- Modify: `lithub/connectors/cdp.py`
- Test: `tests/test_cdp_publishers.py`

改动（保持既有通用路径行为不变）：
1. 把 `_send/_evaluate` 包成实例公开方法 `send/evaluate`（薄包装，原静态方法保留）。
2. 新增 `navigate(ws, url, timeout)`、`list_targets()`（`_http_json("/json/list")`）、
   `wait_new_pdf(pre_existing, download_dir, timeout)`、`http_fetch_pdf_verified(url,
   download_dir, follow_all=False)`（现 `_http_fetch_pdf` 移到实例方法；`follow_all`
   用 `requests.get(allow_redirects=True)` 即可，ASME 需要）。
3. `_find_node` 移至 `cdp_publishers/_base.py`（或同包 `cdp_find.py`），cdp.py 改为
   from-import，SD 专用流程暂不动。
4. `download_via_doi` 在挑战检测后插入：
```python
from .cdp_publishers import collect
strategy = collect().resolve(host)
if strategy is not None:
    ctx = {"download_dir": download_dir, "page_timeout": page_timeout,
           "verify_timeout": verify_timeout, "domain_gate": domain_gate,
           "download_timeout": download_timeout,
           "pre_existing": pre_existing, "doi": doi}
    out = strategy.run(self, ws, ctx)
    if out.get("status") != "unhandled":
        return out
# ...原通用流程继续（策略可返回 unhandled 主动放弃）
```
   注意 `pre_existing` 快照必须发生在 navigate 之前（现位置已正确，ctx 构造提前即可）。

**验证：** `pytest tests -v` 全绿（既有测试套件不回归）+ 冒烟篇重跑一次
（Copernicus 应命中 `via: viewer:...` 而非 generic）。

### Task B4: 迁移 9 家策略文件

**Files（全部 Create，位于 `lithub/connectors/cdp_publishers/`）：**

每家 = NAME/DOMAINS/run 三件套，参数来自 skills/cdp-skills 实战沉淀：

| 文件 | 模板 | 关键参数（实战 selector） |
|---|---|---|
| `mdpi.py` | click_flow | `a.UD_ArticlePDF`；无查看器；文件名 `-v3` 后缀可接受 |
| `sage.py` | click_flow | `button[data-id="article-toolbar-pdf"]`, `button[aria-label="PDF"]`；render_wait 15s；http_direct=False（SAGE 无直链） |
| `aiaa.py` | click_flow | href 须含 `/doi/pdf/` 且 `download=true`（防 Read Now 预览）→ require_marker 逻辑进 resolve_pdf_href 的 JS 判定 |
| `copernicus.py` | viewer_flow | `a.triangle[href*=".pdf"]`；viewer_wait 120、download_wait 330（服务器极慢） |
| `springer.py` | viewer_flow | `a.c-pdf-download__link`；entry=navigate 到 `https://link.springer.com{href}`；button_names 含小写 |
| `aip.py` | viewer_flow | `a.article-pdfLink`（拼 `https://pubs.aip.org{href}`）；viewer_wait 90 |
| `iop.py` | viewer_flow | `a.wd-jnl-art-pdf-button-main`；entry=navigate（禁 JS click）；main_match=`('iopscience' in u and '/pdf' in u)`；download_wait 1200；头部注释标注"需代理 connectors.cdp.proxy" |
| `sciencedirect.py` | 自定义 run | 从 cdp.py `_download_sciencedirect` 原样迁出（双 Cloudflare 门 + 签名过期禁刷新 + 三层 iframe pierce）；cdp.py 删除该方法改调策略 |
| `asme.py` | token_bypass_flow | `a.article-pdfLink`, `a[data-doctype="contentPdf"]` |

每文件头注释：来源 skill、验证状态字段 `VERIFIED = "verified-skill"  # pending-live`。

**Step 1:** 写 9 文件（SD/ASME/IOP 三个特殊的完整写，其余参数化）。
**Step 2:** `pytest tests/test_cdp_publishers.py -v`：加 import 烟测——
```python
def test_all_strategies_importable():
    from lithub.connectors.cdp_publishers import collect
    reg = collect()
    names = {s.name for s in reg._strategies}
    assert {"mdpi","sage","aiaa","copernicus","springer","aip","iop",
            "sciencedirect","asme"} <= names
def test_doi_prefix_mapping_sane():  # 每个 strategy 的 domains 与预期 host 一致
    ...
```
**Step 3:** `pytest tests -v` 全绿；重启 uvicorn 生效。

### Task B5: 代理参数 + 单篇 gate 补缺

**Files:**
- Modify: `lithub/connectors/cdp.py:87-99`（start() 追加 proxy）
- Modify: `lithub/main.py:737-757`（单篇下载接 gate）
- Modify: `web/app.js`（单篇 gate 复用 showCdpVerifyModal）
- Modify: `config/config.example.json`（`connectors.cdp.proxy` 注释示例）

1. `CdpDownloader.__init__(..., proxy: str | None = None)`；`start()` 在 proxy 非空时
   追加 `--proxy-server={proxy}`。main.py 两处构造读 `cfg.get("connectors.cdp.proxy")`。
2. 单篇 `/api/download/{paper_id}`：复用 `_cdp_gate` 模式过重（批量状态结构绑定 batch_id）。
   最小实现：单篇也走 batch 通道（前端把单篇按钮改为 batch(1 篇)）或单篇路径内嵌一个
   同步 gate（轮询 `/api/download/gate`）。**取前者**（前端 `b-download` 按钮改调
   `/api/cdp/batch`，删除重复逻辑；后端零改）。验证：UI 点单篇下载 → 弹窗出现。

---

## 阶段 C：逐家实测（人机验证需用户配合）

### 通用流程（每家一遍）
1. 确认服务在跑、策略已加载（重启后端）。
2. 选一篇该社无 PDF 的文章（A1 的 SQL 改 DOI 前缀；没有就 INSERT 测试行）。
3. `POST /api/cdp/batch {paper_ids:[pid]}` → 轮询 progress。
4. `pending_domain` 出现：若 Chrome 窗口出现挑战 → **提醒用户**（消息模板见下）；
   用户完成后 confirm-domain。
5. 记录到 `docs/plans/cdp-live-test-2026-09.md`：
   `| 出版社 | DOI | 结果 | via | 耗时 | 是否人工 | 失败原因 |`

**提醒用户模板：**
> 请到弹出的 Chrome 窗口完成 {domain} 的人机验证（可能需要点击复选框）。
> 完成后回复"准备好了"，我会继续推进下载。

**顺序与预期**（OA→订阅→高风险）：
1. MDPI `10.3390/*`（全自动预期）
2. Copernicus `10.5194/xxx-10-0000-2025`（慢，330s 级）
3. Springer（订阅态未知）
4. SAGE、5. AIAA、6. ASME、7. AIP（订阅态未知；AIAA 防误点逻辑受检）
8. ScienceDirect（Cloudflare×2 → 必然需要用户；签名 5min 纪律受检）
9. IOP —— **暂缓**：`connectors.cdp.proxy` 配 `http://127.0.0.1:7890` 且用户开
   Clash 后再测（CAPTCHA 概率高，正好验证弹窗）。

### 收尾任务
- 全部实测后：更新每策略文件头 `VERIFIED` 状态；把失败模式回填对应 cdp skill 的坑表。
- `docs/plans/cdp-live-test-2026-09.md` 汇总表 + 结论（≥6/8 家 downloaded 即达标）。

## 验收

1. `pytest tests -v` 全绿（含新注册表/模板测试）。
2. 新增出版社演示：写一个只有 NAME/DOMAINS/selector 的最小策略文件能被发现并参与
   resolve（单测覆盖即可，不实测）。
3. 实测表 ≥6/8 家 downloaded；每条失败有 reason 归因。
4. 人机验证弹窗链路（gate→暂停→confirm→推进）在 ≥1 家实测中被真实走通。
