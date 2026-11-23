# CDP 出版社插件接口与实战验证 — 设计文档

日期：2026-09-01
状态：按推荐选项定稿（用户离席未确认方向，以下三个决策点标注【可调】，用户返回后可推翻重排）

## 0. 三个关键决策（【可调】）

| 决策点 | 选择 | 备选 |
|---|---|---|
| 推进顺序 | 冒烟测试 → 重构接口 → 逐家实测 | 先重构再测 / 只测现状 |
| 插件形态 | Python 策略文件（每社一个 .py） | 声明式 JSON / 混合 |
| IOP 实测 | 暂缓，等用户开 Clash 代理（127.0.0.1:7890） | 无代理硬测 / 跳过 |

理由：9 个实战 skill 证明出版社差异大到 JSON 表达不了（ASME token 旁路、SD 双 Cloudflare、
IOP 禁 JS click + 强制代理、Springer 标签小写）；冒烟测试成本低且给重构定基线。

## 1. 背景与现状

### 1.1 项目内实现（lithub/connectors/cdp.py，约 500 行）
- 单类 `CdpDownloader`，唯一入口 `download_via_doi(doi, ...)`：
  doi.org → Cloudflare 标题检测（等人过验证，poll `verify_timeout`）→ ScienceDirect
  专用流程（内嵌）→ 硬编码 selector 列表（MDPI `a.UD_ArticlePDF`、Copernicus
  `a.triangle[href*=".pdf"]`、SD `li.ViewPDF a`、generic `a[href$=".pdf"]`）→
  OA 直链 HTTP（魔数校验）或 JS click → 目录轮询等新 PDF。
- 人机验证机制（用户认可、必须保留）：
  - 单篇路径：挑战标题出现 → `_wait_for_challenge_resolution` 等人（180s），超时返回
    `verification_required` 且不关 Chrome。
  - 批量路径（`/api/cdp/batch`）：`domain_gate` —— 每个域名**首访必停**（无论有无验证码），
    后台线程 `threading.Event` 挂起 ≤30min → 前端 `showCdpVerifyModal` 弹窗
    （"我已过掉人机验证" / "跳过本篇"）→ `POST /api/cdp/batch/{id}/confirm-domain`
    `{domain, ok}` 继续/跳过。
- 缺口：单篇 `/api/download/{paper_id}` 未接 domain_gate。

### 1.2 实战沉淀（skills/cdp-skills/，9 家，全部实战过）
三类流程：
1. **直接点击下载**：AIAA、SAGE、MDPI —— 文章页 selector 点击即落盘，无查看器。
2. **Chrome PDF 查看器穿透**：AIP、Copernicus、IOP、Springer、ScienceDirect ——
   等 main target + extFrame（`chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai`）
   → `DOM.getDocument(depth:-1, pierce:true)` 递归穿 closed shadow DOM →
   `CR-ICON-BUTTON`/`cr-icon-button`（Springer 小写）`id=save` 且
   `title=下载|Download`（双 save 靠 title 区分）→ `DOM.getBoxModel` +
   `Input.dispatchMouseEvent` 真实点击。
3. **特殊旁路**：ASME（navigate 到 PDF 链接 → 读重定向后
   `watermark02.silverchair.com?token=...` 最终 URL → 纯 HTTPS 直下，禁用查看器流程）、
   ScienceDirect（签名 5 分钟过期禁刷新 + 文章页/预览页**两次** Cloudflare）。

各家关键 selector（实战验证过的）：
- AIAA `10.2514`: `a[href*="/doi/pdf/"][href*="download=true"]`（防误点 Read Now 预览）
- AIP `10.1063`: `a.article-pdfLink`（拼 `https://pubs.aip.org{href}`）→ 查看器
- ASME `10.1115`: `a.article-pdfLink` / `a[data-doctype="contentPdf"]` → token 旁路
- Copernicus `10.5194`: `a.triangle[href*=".pdf"]` 或按 DOI 直接构造 PDF URL → 查看器
- IOP `10.1088`: `a.wd-jnl-art-pdf-button-main` 取 href 后**必须 Page.navigate**
  （JS click 被 target=_blank 弹窗拦截）→ 查看器；target 匹配按 `/pdf` 路径结尾；
  强制代理；偶发 CAPTCHA（标题 verif/check/human，等 60s）
- MDPI `10.3390`: `a.UD_ArticlePDF` 直接 click（Content-Disposition: attachment）
- SAGE `10.1177`: `button[data-id="article-toolbar-pdf"]` / `button[aria-label="PDF"]`
- ScienceDirect `10.1016`: `li.ViewPDF a`（绝不能文本匹配，页面 30-40 个同名链接）→
  pdf.sciencedirectassets.com 三层嵌套查看器
- Springer `10.1007`: `a.c-pdf-download__link` → `/content/pdf/{doi}.pdf` → 查看器
  （小写 `cr-icon-button`）

### 1.3 实测战绩（<文献根目录>）
- 成功：ASME 8/8、Elsevier 7/7、MDPI 2/2、Copernicus 3/3（CDP 1 + HTTP 直链 2）。
- 失败：IOP 会议论文 `10.1088/1742-6596/0000/0/000000` 三方式全败；Sci-Hub 18 篇拿不到。
- 通用失败模式：查看器保存按钮点击不稳（PDF viewer 未就绪 / shadow DOM 未渲染 /
  title 不匹配 → "Could not click download button"）。

### 1.4 本机环境（2026-09-01 探测）
- Chrome（配置路径 `<Chrome 路径>`）✓、Edge ✓
- 代理：7890/7897/10808/1080 全关 → IOP 实测暂缓
- 项目配置 `config/config.local.json` 已有 `connectors.cdp` 节
- 服务端口 8765，库 `data/library.db`（170 篇）

## 2. 目标

1. **插件接口**：新增出版社 = 在 `cdp_publishers/` 加一个策略文件，核心代码零改动。
2. **策略迁移**：9 家实战策略全部进项目，每家文件头标注验证状态
   （`verified-skill`（来自实战 skill）/ `verified-live`（本次实测通过）/ `pending`）。
3. **实战验证**：逐家用真实 DOI 走完整链路（批量 API + domain gate 弹窗 + 专用 Chrome），
   产出实测记录表。需要人工过验证时明确提醒用户。
4. **补缺口**：单篇下载路径接 domain gate；CdpDownloader 支持可选代理参数（IOP）。

非目标（YAGNI）：不做 Sci-Hub；不做 IEEE Xplore（付费标准，实战已证不可下）；
不改 MinerU/MD 转换链路。

## 3. 架构设计

### 3.1 目录与模块

```
lithub/connectors/
  cdp.py                 # 收缩为：CdpDownloader（Chrome 生命周期）+ CdpSession
                         #（协议原语）+ 通用兜底流程 + PublisherRegistry
  cdp_publishers/
    __init__.py          # 自动收集本包内策略模块，注册进 PublisherRegistry
    _base.py             # PublisherStrategy 基类 + 三个流程模板
    mdpi.py              # DirectClickFlow 参数化实例
    sage.py
    aiaa.py
    copernicus.py        # ViewerFlow 参数化实例
    springer.py
    aip.py
    iop.py               # ViewerFlow + 代理要求标注 + navigate 入口
    sciencedirect.py     # 从 cdp.py 迁出的双 Cloudflare 查看器流程
    asme.py              # TokenBypassFlow
```

### 3.2 策略接口

```python
class PublisherStrategy:
    name: str                    # "mdpi"
    domains: tuple[str, ...]     # host 后缀匹配，如 ("mdpi.com",)

    def build(self) -> Flow:     # 返回可执行流程（模板实例或自定义）
        ...
```

三个流程模板（`_base.py`，吸收 9 家 skill 的坑位处理）：

```python
@dataclass
class ClickFlow:          # 模板1：直接点击
    link_selectors: list[str]        # 按优先级排列
    require_marker: str | None       # 如 AIAA 要求 href 含 download=true
    render_wait: float = 15          # 渲染轮询（坑：链接慢）
    http_direct: bool = True         # 先试 OA 直链再点击

@dataclass
class ViewerFlow:         # 模板2：查看器穿透
    link_selectors: list[str]
    entry: "navigate" | "click"      # IOP 必须 navigate，其余 click
    main_match: callable             # main target URL 判定（IOP 按 /pdf 结尾）
    button_node_names: tuple = ("CR-ICON-BUTTON", "cr-icon-button")
    viewer_wait: float = 120         # Copernicus 极慢
    click_retries: int = 10
    download_wait: float = 330
    before_navigate_hook = None      # SD：二次 Cloudflare 门 + 签名过期纪律

@dataclass
class TokenBypassFlow:    # 模板3：重定向 URL 纯 HTTPS 直下（ASME）
    link_selectors: list[str]
    ...
```

自定义流程 = 继承 `PublisherStrategy` 直接实现 `run(session, ctx)`（SD 的
双 Cloudflare、二次导航就用这个口）。流程内可用 `CdpSession` 提供的原语：

```
navigate / evaluate / wait_challenge_resolution / find_and_click_save_button
wait_new_pdf(dir, pre_snapshot, timeout) / http_fetch_pdf(url, dir) / read_final_url
```

### 3.3 解析与兜底

`download_via_doi` 逻辑变为：
1. navigate doi.org → domain_gate（不变）→ 挑战检测（不变）
2. `registry.resolve(hostname)` → 命中策略 → 策略流程接管，结果 dict 直接返回
3. 未命中 → 现有通用流程原样保留（generic selector + OA 直链 + 点击），行为不回退

新增策略注册是**纯增量**：`cdp_publishers/__init__.py` 用 `pkgutil.iter_modules`
自动收集，加文件即生效。

### 3.4 配套小改

- `CdpDownloader.start()` 追加可选 `--proxy-server`（`connectors.cdp.proxy`，默认空）。
- 单篇 `/api/download/{paper_id}` 接 domain gate：复用批量 gate 的确认 API 形态，
  前端复用 `showCdpVerifyModal`（单篇也"首访必停"）。
- 结果 dict 增加 `via: "publisher:<name>"` 便于实测记录归因。

## 4. 人机验证协作流程（与用户的约定）

1. 到达需要人工的步骤时，助手明确提示："请在弹出的 Chrome 窗口里完成 XX 站的人机验证，
   完成后告诉我'准备好了'"。
2. OA 站（MDPI/Copernicus/Springer OA）通常无验证 → 全自动，不打扰用户。
3. SD/ASME/AIP/IOP 走机构订阅或可能出现 Cloudflare → 按域名暂停等确认（gate 机制），
   用户过完验证后由助手调 confirm-domain API 推进（或用户点 Web 弹窗按钮）。
4. 每家实测结果记入 `docs/plans/cdp-live-test-2026-09.md`：DOI、状态、via、
   耗时、是否需要人工、失败原因。

## 5. 实测清单（顺序按"无人工 → 有人工 → 需代理"）

| # | 出版社 | DOI（候选，来自实战库） | 预期人工介入 |
|---|---|---|---|
| 1 | MDPI | 10.3390/journal00000000 | 无（OA） |
| 2 | Copernicus | 10.5194/xxx-10-0000-2025 | 无（OA，慢） |
| 3 | Springer | 10.1007/s00000-000-0000-0 | 视订阅 |
| 4 | SAGE | 10.1177/（实测时从库内选） | 视订阅 |
| 5 | AIAA | 10.2514/1.J060123 或库内 | 视订阅 |
| 6 | ASME | 10.1115/XX0000-00000 | 视订阅 |
| 7 | AIP | 10.1063/5.x（库内选） | 视订阅 |
| 8 | ScienceDirect | 10.1016/j.example.2024.122131 | 可能 Cloudflare×2 |
| 9 | IOP | 10.1088/1742-6596/0000/1/000000 | 暂缓：需代理 |

（实际 DOI 以测试时库内/用户提供为准；同一 DOI 已有 PDF 时先在 UI 删除或换篇。）

## 6. 测试与验收

- 单测（离线，pytest）：registry 域名解析（精确/后缀/未命中兜底）、
  三个模板的 selector 优先级逻辑（mock CdpSession）、`require_marker` 防误点逻辑。
- 冒烟（阶段 A，重构前基线）：批量 API 跑 MDPI 或 Copernicus 一篇端到端。
- 实测验收：9 家中 ≥6 家（暂缓 IOP 则 8 家中 ≥6 家）`status=downloaded` 且
  `mv2.land_pdf` 落库 `pdf_status=available`；失败项必须有可归因 reason 并回填 skill。

## 7. 风险

- 网络共享盘（<网络共享盘>）上跑 uvicorn/Chrome 下载目录 IO 慢 → 下载目录用
  项目本地 data/，可接受。
- 机构订阅状态未知：非 OA 篇可能整体失败 → 实测表如实记录，不虚报（实战教训）。
- Chrome 升级可能改 PDF 查看器扩展 id → extFrame 匹配失败时 reason 给出 target 列表
  便于诊断。
