# LiteratureHub

> 本地文献管理系统 —— 类 NoteExpress 的轻量替代。非破坏索引、元数据规范化、
> PDF/Markdown 双资产、全文检索(含中文子串)、去重合并(可撤销)、引用导出、
> AI 助手与知识库问答。

纯本地运行:一个 SQLite 文件就是你的全部数据,**扫描/导入永不修改原始文件**。

---

## 目录

- [特性](#特性)
- [快速开始](#快速开始)
- [下载后还需要准备什么](#下载后还需要准备什么) ← **第一次用,先看这一节**
- [配置详解](#配置详解) ← **该在哪里配置什么,看这一节**
  - [1. 配置文件在哪](#1-配置文件在哪)
  - [2. 可选服务与密钥(secrets/)](#2-可选服务与密钥secrets)
  - [3. 代理 / mihomo(部分出版商必需)](#3-代理--mihomo部分出版商必需)
  - [4. 专用浏览器](#4-专用浏览器)
  - [5. 路径映射(path_map)](#5-路径映射path_map)
  - [6. 下载行为微调](#6-下载行为微调)
- [使用](#使用)
- [目录结构](#目录结构)
- [设计原则](#设计原则)
- [常见问题](#常见问题)
- [开发](#开发)
- [许可与免责](#许可与免责)

---

## 特性

| 能力 | 说明 |
|---|---|
| **非破坏索引** | 只读扫描文献树,原文件永不移动/改名/删除;导入只**复制**进 `data/library/` |
| **多源导入** | 识别论文目录、md 树、MinerU 输出目录、散装 PDF 等多种树形结构 |
| **元数据规范化** | 每个字段带 (来源, 置信度) 溯源;**手动修改永不被自动来源覆盖** |
| **全文检索** | SQLite FTS5 + trigram,中文子串检索可用 |
| **去重合并** | 同 DOI 建议保留正本、一键批量合并、**逐条可撤销**(`merge_log` 审计) |
| **引用导出** | BibTeX 与 GB/T 7714(期刊/学位论文/会议自动分型) |
| **PDF 获取** | 开放获取直链优先,其次 CDP 驱动真实浏览器按**出版商插件**(内置 29 家)下载;遇到人机验证就暂停等人处理,不绕过;入库前校验 PDF 完整且确为本篇 |
| **PDF → Markdown** | 接入 MinerU,转出的 Markdown 进库参与检索 |
| **AI 助手** | 摘要 / 要点 / 标签建议 / 单篇问答 / 全库知识库问答(任何 OpenAI 兼容端点,或本地 Ollama) |
| **如实报错** | 未配置的服务返回 501 并说明原因,**绝不伪造数据** |

---

## 快速开始

### 方式一:Windows 安装包(不用装 Python)

1. 在本仓库的 **Releases** 页下载 `LiteratureHub-Setup-x.y.z.exe`,双击安装。
   不需要管理员权限,装在 `%LOCALAPPDATA%\Programs\LiteratureHub`。
2. 从开始菜单启动 **LiteratureHub**:它会打开一个控制台窗口,并自动弹出浏览器页面。
3. 要停止,关掉那个控制台窗口,或在页面里点「关闭后台服务」。

- **首次运行的蓝色提示**:安装包没有数字签名,Windows 第一次运行时会显示
  "已保护你的电脑"。点「更多信息」→「仍要运行」即可。个别杀毒软件可能误报,原因相同。
- **配置、数据库、密钥都在安装目录里**:`config\`、`data\`、`secrets\`。
  卸载**不会**删除它们——那是你的文献库;想彻底清空,卸载后手动删掉整个安装目录。
- 浏览器路径已预填 Chrome 的标准位置,装在别处才需要改(见【下载后还需要准备什么】)。
- 运行不正常时,在命令提示符里执行
  `"%LOCALAPPDATA%\Programs\LiteratureHub\LiteratureHub.exe" --selftest`:
  它逐项检查运行环境并打印结果,不启动服务。把这个输出发给维护者即可。
- 安装向导是英文的,应用界面是中文。

### 方式二:从源码运行

#### 环境要求

- **Python 3.10+**(Anaconda 也可以)
- 一个 Chrome 或 Edge(只有"从出版商网站下载 PDF"用到;配置模板已预填标准路径,
  浏览器装在别处时见【下载后还需要准备什么】)

#### 三步跑起来

```bash
# 1) 依赖
pip install -r requirements.txt

# 2) 配置(可选但推荐):复制模板
cp config/config.example.json config/config.local.json
#    Windows: copy config\config.example.json config\config.local.json
#    然后按【配置详解】填你想启用的服务

# 3) 启动
python -m uvicorn lithub.main:app --host 127.0.0.1 --port 8765
# 浏览器打开 http://127.0.0.1:8765
```

**Windows 用户**也可以直接双击 `start.bat`:它会自动装依赖 → 首次建库 → 启动服务 → 打开浏览器。

> 首次启动会自动创建空的 `data/library.db`(SQLite),不需要任何初始化脚本。

---

## 下载后还需要准备什么

仓库里只有程序本身:数据库、文献、密钥、浏览器、代理都**不随仓库分发**。按下表备齐即可;
标"可选"的不准备也能正常使用,对应功能会如实提示"未配置"。

| 要准备的 | 什么时候需要 | 怎么准备 | 没有的话 |
|---|---|---|---|
| Python 3.10+ | 从源码运行时必需(安装包已自带) | python.org 或 Anaconda | 用安装包即可 |
| Python 依赖包 | 从源码运行时必需(安装包已自带) | `pip install -r requirements.txt`(Windows 双击 `start.bat` 会自动装) | 启动时报缺模块 |
| 一个 Chrome 或 Edge | 从出版商网站下载 PDF 时 | 安装浏览器即可;配置模板已预填 Chrome 的标准路径,装在别处才需要改 `connectors.cdp.chrome_path`(见下一小节) | 其余功能照常;下载 PDF 时单篇报 `cdp is not configured`、批量显示 `chrome failed to start` |
| `config/config.local.json` | 想改默认行为时 | 不用自己建:首次启动会从 `config.example.json` 复制一份,改它就行 | 全部使用默认值 |
| 你自己的文献 | 想建文献库时 | 界面上「导入目录」,只读扫描,不动原文件 | 空库——仓库不带任何文献和数据库 |
| 机构订阅的登录态 | 下载需要订阅的论文时 | 在专用浏览器窗口里登录一次(见【4. 专用浏览器】) | 只能拿到开放获取的 PDF |
| Elsevier API Key | 可选 | <https://dev.elsevier.com> → `secrets/elsevier_api_key.txt` | 「在线搜索」提示未配置 |
| MinerU Token | 可选 | <https://mineru.net> → `secrets/mineru_token.txt` | 「批量转 Markdown」提示未配置 |
| AI 密钥,或本地 Ollama | 可选 | 任何 OpenAI 兼容服务 → `secrets/ai_api_key.txt`;不想用云服务就装 Ollama,免密钥 | AI 摘要 / 问答提示未配置 |
| Unpaywall 邮箱 | 可选 | `secrets/unpaywall_email.txt` | 自动改用 OpenAlex 探测开放获取 PDF |
| 代理程序(如 mihomo) | 可选 | 见【3. 代理 / mihomo】;代理内核和订阅要自备 | IOP 等必须走代理的出版商下不了,其余不受影响 |

密钥文件的写法见【2. 可选服务与密钥】。

### 浏览器路径:`chrome_path`

配置模板里已经预填了 Chrome 在 Windows 上的标准位置,装了 Chrome 的机器不用改。
浏览器装在别处(或只用 Edge、绿色版、Chrome for Testing)时,把 `connectors.cdp.chrome_path`
改成它的实际路径。**`chrome_path` 留 `null` 时程序不会去找浏览器**,「下载 PDF」会直接报
`cdp is not configured. set connectors.cdp.chrome_path in config/config.local.json`。
常见安装位置如下:

| 系统 | 常见安装位置 |
|---|---|
| Windows | `C:\Program Files\Google\Chrome\Application\chrome.exe`<br>`C:\Program Files (x86)\Google\Chrome\Application\chrome.exe`<br>`C:\Program Files\Microsoft\Edge\Application\msedge.exe`<br>`C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe` |
| macOS | `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` |
| Linux | `/usr/bin/google-chrome`、`/usr/bin/chromium`、`/usr/bin/chromium-browser` |

配置文件是 JSON,Windows 路径里的反斜杠要写成两个,例如
`"C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe"`。

**填写的路径在磁盘上不存在时**,程序才会退而按上表的顺序去找,用第一个存在的。
绿色版、便携版或装在别处的浏览器(例如 Chrome for Testing)不在表里,只能靠 `chrome_path` 指定。

浏览器起不来时:批量下载面板里每篇显示 `error: chrome failed to start`;单篇下载会把具体错误
显示出来。遇到这种情况,先检查 `chrome_path`。

---

## 配置详解

### 1. 配置文件在哪

| 文件 | 作用 | 是否入库 |
|---|---|---|
| `config/config.example.json` | **模板**,含全部可配置项与说明 | ✓ 提交 |
| `config/config.local.json` | **你自己的配置**,从这里读 | ✗ gitignore |

**做法**:复制 `config.example.json` → `config.local.json`,再改后者。所有 `*_file`
字段都是**相对库根目录**的路径(如 `secrets/mineru_token.txt` = `<库根>/secrets/mineru_token.txt`)。

留 `null` 的项表示不启用;对应功能会在界面上如实提示「未配置」,本地功能不受影响。

---

### 2. 可选服务与密钥(`secrets/`)

**密钥一律放在 `secrets/` 目录**(该目录已 gitignore,只保留一份 `README.md` 说明)。
每个文件**只写一行原始值**,不要加引号或 `KEY=` 前缀。

| 功能 | 密钥文件 | 配置键(config.local.json) | 去哪里申请 |
|---|---|---|---|
| **Scopus 在线检索** | `secrets/elsevier_api_key.txt` | `connectors.elsevier.api_key_file` | https://dev.elsevier.com(免费 2000 次/周) |
| **PDF→Markdown 转换** | `secrets/mineru_token.txt` | `connectors.mineru.token_file` | https://mineru.net → API Keys |
| **AI 助手** | `secrets/ai_api_key.txt` | `connectors.ai.api_key_file` | 任何 OpenAI 兼容服务(如智谱) |
| **开放获取探测** | `secrets/unpaywall_email.txt` | `connectors.unpaywall.email_file` | 填邮箱即可,无需注册 |

**不想用 AI 云服务?** 改用本地 Ollama(完全免密钥):

```json
"ai": {
  "provider": "ollama",
  "base_url": "http://127.0.0.1:11434/v1",
  "model": "qwen2.5:7b"
}
```

**MinerU 注意事项**:单文件有 **200 页上限**,超限会明确报错;扫描版 PDF 也能 OCR,
但耗时较长。

---

### 3. 代理 / mihomo(部分出版商必需)

#### 为什么需要

部分出版商(如 IOP `10.1088`)**直连会停在 Radware 人机验证页**。配上代理即可正常下载。

**只有名单内的域名走代理。** 填了 `proxy` 之后,浏览器不再整体挂代理,而是加载本服务
生成的 PAC(`http://127.0.0.1:<端口>/proxy.pac`):只有 `proxy_domains` 里的域名经过
代理,**其余一律直连**。原因是机构订阅大多按 IP 授权——出版商请求一旦被代理带出
机构网络,页面就只剩摘要、没有 PDF 入口。所以想让 IOP 走代理,必须把它列进名单;
名单留空等于不用代理,填 `["*"]` 才是"全部走代理"。

#### 两步配好

**第一步:准备无 GUI 代理内核**

```bash
python scripts/setup_mihomo.py            # 自动下载对应平台内核到 tools/mihomo/
# 国内网络加镜像或代理:
python scripts/setup_mihomo.py --mirror https://ghfast.top
python scripts/setup_mihomo.py --proxy http://127.0.0.1:7890
```

然后把你**自己的订阅配置**放成 `tools/mihomo/config.yaml`,确认其中的 `mixed-port`
与下面配置里的 `port` 一致(默认 7890)。细节见 `tools/mihomo/README.md`。

**第二步:在 `config/config.local.json` 里配置**

```json
"cdp": {
  "proxy": "http://127.0.0.1:7890",
  "proxy_domains": ["iopscience.iop.org", "iop.org"],
  "proxy_autostart": {
    "exe": "tools/mihomo/mihomo-windows-amd64.exe",
    "args": ["-d", "tools/mihomo", "-f", "tools/mihomo/config.yaml"],
    "port": 7890,
    "health_url": "https://www.google.com",
    "start_timeout": 25
  }
}
```

#### 所有权原则(重要)

配了 `proxy_autostart` 之后:

- 代理端口**已在监听** → 只复用,**绝不动它**(比如你自己开着的 Clash/v2ray);
- 端口空闲 → 本项目启动内核,任务结束**只关闭自己启动的那个**;
- 不配 `proxy_autostart` → 只做探测,代理没开就在日志里明说。

换句话说:**你手动开的代理,项目不会碰;项目自己开的,项目自己收。**

#### 已经有代理了?

直接用你现有的:填 `proxy` 和 `proxy_domains`,但**不填** `proxy_autostart` 即可:

```json
"cdp": {
  "proxy": "http://127.0.0.1:7890",
  "proxy_domains": ["iopscience.iop.org", "iop.org"]
}
```

#### 自检

```bash
curl -x http://127.0.0.1:7890 -I https://www.google.com   # 200 之类才算通
```

> 端口开着 ≠ 节点可用。项目内置了同样的健康检查(`health_url`),不通过会在日志里说明。

---

### 4. 专用浏览器

PDF 下载会启动一个**独立的** Chrome 实例(自己的 profile、自己的调试端口),
不会影响你日常用的浏览器。

```json
"cdp": {
  "chrome_path": "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe",  // 必填:浏览器可执行文件,留 null 下载功能报未配置
  "user_data_dir": "data/chrome-profile", // 独立 profile(含出版商登录态,已 gitignore)
  "debug_port": 9222                      // 被占用时自动 +1 顺延
}
```

- **登录态**:需要机构订阅的出版商,在这个专用浏览器窗口里登录一次即可,登录态保存在
  `user_data_dir` 里,之后所有批次复用。想先登录再跑批次:

  ```bash
  python scripts/open_login_chrome.py --open https://某出版商站点/   # 起一个/接上登录窗口,并打开该网址
  python scripts/open_login_chrome.py --logins                        # 只看各出版商是否已登录(只数域名,不读 cookie 值)
  # Windows 也可以直接双击 scripts\open-login-chrome.bat
  ```

  这个窗口已经开着时,批次会**直接接上**它而不是另起一个,跑完也**不会关**它;
  批次只在里面"借"一个新标签干活,不动你正在看的标签页。
- **人机验证**:下载器会识别当前页面是不是验证页(Cloudflare、Imperva、Radware、
  Akamai、AWS WAF、DataDome、PerimeterX、Kasada、hCaptcha、reCAPTCHA,以及极验、
  数美、易盾、腾讯、阿里等国内验证码),命中时在任务面板里写明**是哪一种**并等你
  在窗口里手动完成,然后点「重试本篇」。项目**不会**尝试绕过(这是设计选择,不是缺陷)。
- **为什么必须是专用的非默认资料目录**:Chrome 136 起对默认资料目录禁用远程调试端口;
  而把默认资料目录**复制或 junction** 到别处再启动,Chrome 会因解不开加密 cookie 而
  把登录态直接删掉。所以请始终用这里配置的独立目录,**不要复制、不要 junction**。
- 模板里已预填 Chrome 的标准路径,浏览器装在别处时改成实际路径;留 `null` 不会自动找浏览器。
  各系统的路径示例见【下载后还需要准备什么】。

---

### 5. 路径映射(`path_map`)

换了机器、迁移了盘、或文献放在网络共享盘上时,库里记录的旧路径会失效。用前缀映射解决:

```json
"path_map": {
  "X:\\old-machine\\papers": "D:\\papers\\my-library",
  "\\\\192.168.1.10\\share": "D:\\local-copy"
}
```

键 = 库里记录的旧前缀,值 = 本机实际前缀。读取 PDF/MD 时自动替换。

---

### 6. 下载行为微调

都在 `connectors.cdp` 下,不配就是默认行为(`config.example.json` 里有同样的说明):

| 键 | 作用 |
|---|---|
| `proxy_domains` | 见上:只有名单内的域名走代理,其余直连 |
| `unobtainable_domains` | 你**人工**认定"拿不到 PDF"的出版商域名(按域名后缀匹配)。命中后不下载、不弹面板,批次里记为 `publisher_blocked`。这是人的决定,项目不会自动识别付费墙 |
| `doi_url_overrides` | `{"DOI 前缀": "站点 URL 模板"}`。个别期刊的 doi.org 记录损坏、但自家站点能打开,例如 `{"10.7527/": "https://hkxb.buaa.edu.cn/CN/{doi}"}`(`{doi}` 会替换成完整 DOI) |
| `domain_gate` | 批次首次进入某家出版商时,是否先暂停等你确认(默认 `true`) |

---

## 使用

界面上方的功能按钮依次是:

1. **导入目录** —— 选一个文献根目录,**只读**扫描(支持多层嵌套,不移动任何文件);
2. **审核队列** —— 逐字段确认/修改低置信度的元数据;
3. **重复处理** —— 同 DOI 合并、同哈希副本标记(都可撤销);
4. **在线搜索(Elsevier)** —— 检索 Scopus 并勾选入库(需 Elsevier key);
5. **补全元数据** —— 按需联网补 DOI/作者/期刊(逐次记账,可在「用量」查看);
6. **知识库问答** —— 基于全库 Markdown 检索作答,回答附来源片段;
7. **批量转 Markdown** —— 选中文献 → MinerU 转 MD(需 MinerU token);
8. **获取 PDF** —— 单篇用文献页的「下载PDF (CDP)」;多篇用「批量获取全文」
   (开放获取直链优先,失败再转浏览器)或「CDP批量下载」(仅限文献类且没有 PDF 的条目,
   单批最多 500 篇)。需要你处理时,任务面板会暂停并说明原因。

左侧是按年份/分组/标签的浏览树;搜索框支持中英文与中文子串。

---

## 目录结构

```
LiteratureHub/
├── lithub/                    # 后端(FastAPI + SQLite)
│   ├── main.py                #   全部 API 路由与批处理编排
│   ├── db.py                  #   数据库 schema 与访问层(唯一数据源)
│   ├── importer.py            #   非破坏导入器
│   ├── scanner.py             #   异构目录树扫描
│   ├── extract.py             #   本地元数据提取
│   ├── classify.py            #   文献类型判定
│   ├── citations.py           #   BibTeX / GB-T 7714 导出
│   ├── mdrender.py            #   白名单安全 Markdown 渲染
│   ├── managed_v2.py          #   托管库(标题命名、长路径、幂等)
│   ├── pdfcheck.py            #   PDF 完整性判定(下载校验与转 MD 共用)
│   ├── config.py              #   配置加载与 path_map 解析
│   └── connectors/            #   外部服务适配
│       ├── proxy.py           #     代理按需启停(所有权原则)
│       ├── cdp.py             #     浏览器 CDP 下载核心
│       └── cdp_publishers/    #     ★ 每家出版商一个插件文件
├── web/                       # 前端(纯静态,无构建步骤)
├── scripts/                   # 首次启动、迁移、mihomo 准备、打开登录浏览器
├── tests/                     # pytest 套件
├── packaging/                 # Windows 打包(PyInstaller + Inno Setup)
├── config/                    # 配置模板
├── secrets/                   # 凭据(不入库,只留说明)
├── tools/mihomo/              # 代理内核与订阅(不入库,只留说明)
└── data/                      # 运行时数据:数据库、下载的 PDF、profile(不入库)
```

---

## 设计原则

这几条是项目的底线,贡献代码时请一并遵守:

1. **非破坏性** —— 原文件只读;一切拷贝进 `data/library/`;删除操作只允许发生在托管目录内,
   且必须校验路径没有逃逸。
2. **元数据溯源** —— 任何自动写入都要记 `(来源, 置信度)`;**手动修改(1.0)永不被覆盖**。
3. **如实报错** —— 未配置就报未配置,失败就报失败;**绝不伪造成功**(半截的 PDF、
   假的元数据、下错的文献都算伪造)。
4. **可撤销** —— 合并、副本标记这类破坏性操作必须留审计表并能一键回滚。
5. **外部调用记账** —— 每次联网请求写 `api_usage` / `ai_runs`,用户可查。

---

## 常见问题

**Q: 下载的 PDF 呢?我看界面说成功,但文件在哪?**
A: 落在 `data/library/<标题>.pdf`(托管副本)与 `data/downloads/<论文>/`(下载暂存)。
数据库在 `data/library.db`,**这一个文件就是全部数据**,拷走它等于备份了整个库。

**Q: 某篇论文下载失败,提示 `unsupported_publisher`。**
A: 这家出版商还没有对应的下载插件。提示里会给出**建议的文件名**,照
`lithub/connectors/cdp_publishers/_base.py` 的契约加一个 `<name>.py` 就能支持
(核心代码零改动)。欢迎提 PR。

**Q: 提示需要人机验证,窗口一直开着。**
A: 这是有意为之:项目**不会**绕过 Cloudflare/Radware 这类验证。请在打开的窗口里
手动完成验证,然后点面板上的「我已处理好,重试本篇」。

**Q: 批量下载时的「任务面板」是什么?**
A: 整个批次只有这一块面板,全程开着:批进度、当前这篇的状态、浏览器正停在哪个页面,
以及按钮都在一处。需要你看一眼的时刻它都会停下来等人——首次进入某家出版商、检测到
人机验证(面板会写明是哪一种)、注册墙,以及**出版商本身支持、但这一篇页面上没有 PDF
入口**(通常意味着要登录或另行付费)。按钮由后端按当下情况给出:

- **环境没问题,继续本篇** —— 批次第一次进入某家出版商时先问你一句
  (不想被问可设 `connectors.cdp.domain_gate: false`,见【下载行为微调】);
- **我在窗口里处理好了,重试本篇** —— 你在那个 Chrome 窗口里登录 / 过了人机验证 /
  完成注册之后点它,只重试这一篇;
- **跳过本篇** —— 从这篇开始的那一刻起就能点,只跳过这一篇;同一出版商的后续文献
  仍会单独询问(一家出版商往往既有能下的也有另收费的,所以跳过绝不连坐到整个出版商);
- **结束整批** —— 已完成的不受影响,其余标记为未处理。

拿不到全文的文献可能要等满超时才报失败,「跳过本篇」是你随时可用的兜底。

**「记住」记的是这一篇文献,不是出版商。** 勾选「记住这篇文献」并选一个原因
(需要另行付费 / 需要登录注册 / 机构无权限 / 其他)后,这一篇在**以后所有批次**里直接跳过。
误记了在面板里点「撤销记住」,或 `DELETE /api/paper-skips/<文献ID>`
(查看用 `GET /api/paper-skips`)。没有出版商级的记忆——同一家出版商可能既有能下的
也有要收费的,按出版商记忆会把能下的一并跳掉。

被跳过的文献不会消失:会记一条 `skipped_by_user` 的任务记录,并自动加入
「不可获取-无权限/需付费」分组(分组名可在 `lithub/main.py` 的 `SKIP_GROUP` 改)。
这个分组同时就是你的"人工归档":放进去的文献(包括你手工放进去的)批次都不会再尝试,
想重试就先把它移出该分组。面板 10 分钟无人应答时,只自动跳过当前那一篇。

**Q: 批次里每篇的状态是什么意思?**
A: 状态区分的是"该由谁处理",别一律当失败重试:

| 状态 | 含义 | 怎么办 |
|---|---|---|
| ✅ `downloaded` | 已下载,并通过完整性检查与"内容确为本篇"的校验(需 `pymupdf`,已列入 `requirements.txt`),已入库 | — |
| ⏭ `skipped_by_user` / `cancelled` | 你跳过的 / 结束整批时还没处理的 | 需要时重新发起 |
| ⏭ `unsupported_publisher` | 还没有这家出版商的插件 | 按提示新增一个插件文件 |
| ⛔ `publisher_blocked` | 域名在 `unobtainable_domains` 名单里 | 想尝试就把它从名单移除 |
| ⚠️ `no_pdf_link` / 🔒 `no_access` | 页面上没有 PDF 入口 / 出版商只给 Purchase 或 Rent | 多半需登录或无权限,重试无用 |
| 🚫 `delivery_rejected` | 出版商**拒绝投递**(如 Elsevier 的 CPE00002):文章页有入口,但 PDF 请求被拒 | 不是缺插件也不是无权限,稍后重试本篇 |
| 🚫 `wrong_document` | 下载到的 PDF **不是这一篇**(常见于文章已下架、页面只剩"推荐文献") | 已拦截、未入库;到窗口里确认这篇还能不能拿到 |
| 🌐 `site_unreachable` | 浏览器根本没打开站点(网络 / DNS / 超时) | 重试或稍后再试,不需要写插件 |
| ⏳ `human_verify` / `verification_required` | 等你在窗口里过验证 / 验证超时 | 在 Chrome 窗口处理完点「重试本篇」 |

**Q: MinerU 报 `number of pages exceeds limit`。**
A: MinerU 单文件上限 200 页,本项目自动处理:先看 PDF 自带书签里有没有同名章节,
有就只转那一章(整本论文集/书的章节很常见,594 页的书签里只取 11 页那一章),
没有就按 200 页切块转完再合并成一个 Markdown。页数与切分需要 `pymupdf`
(已列在 `requirements.txt`);装上后无需任何配置。

**Q: 转换报 `local pdf is truncated` 是什么意思?**
A: 本地那份 PDF 是**残缺件**(下载被中断,尾部不完整),不是 MinerU 的问题,
重试多少次都一样。请对这篇重新下载一次再转换。项目靠「PDF 尾部的 `%%EOF`
必须位于文件末尾」判定完整性——只检查文件头或"出现过 %%EOF"会放过这类残件,
它们随后会让 MinerU 只回一句难以定位的 `parsing failed`。另一种残件更隐蔽:文件头的
`/Linearized` 声明了总长度,实际只到手上千字节(页数为 0)——现在同样判为不完整。

**Q: 从 Scopus 检索导入的文献只存了第一作者?**
A: 检索接口返回的 `dc:creator` 只带第一作者。现在导入时会再向 Scopus 的文摘接口取
完整作者列表。库里已有的残缺列表可以用「补全元数据」(Crossref / OpenAlex)补齐:
**只增不减**的作者列表视为补全而非覆盖;改名、删人的冲突列表仍然拒绝,
手动修改过的值仍然永不被自动来源覆盖。

**Q: 在开着代理的终端里启动服务,PDF 转 Markdown 全部失败(WinError 10054)?**
A: `requests` 默认读取环境变量 `HTTP(S)_PROXY`;MinerU 是国内服务,请求被代理带到
国外出口就会中途被断开。现在转换客户端的请求一律**不读环境代理**,`start.bat` 启动时
也会先清空这些变量。自己用 uvicorn 启动时,请不要在带代理变量的终端里起服务。

**Q: 中文检索搜不到。**
A: 中文靠 FTS5 trigram 子串模式,不用空格分词——直接输入词的一部分即可命中。

**Q: 我导入后原文件会被动吗?**
A: 不会。扫描是只读的,导入(`manage_files: copy`)只是把文件**复制**进 `data/library/`。
把 `manage_files` 改成 `reference` 则连复制都不做,只索引。

**Q: 能不能不装浏览器就用?**
A: 可以。索引、检索、去重、引用、导入等全部功能都不需要浏览器;只有「从出版商网站
下载 PDF」这一步需要(开放获取的直链下载则不需要)。

---

## 开发

```bash
# 测试(不需要网络,用临时目录与合成文献树)
python -m pytest tests -v

# 新增一个出版商下载插件
#   1) 读 lithub/connectors/cdp_publishers/_base.py 了解契约与三个流程模板
#   2) 复制一个同类插件(如 springer.py / aiaa.py)改成你的选择器
#   3) 在 tests/test_cdp_publishers.py 里加一条域名解析用例
```

**加插件的关键**:文件头用 `VERIFIED` 标注验证状态(`verified-live` / `pending`),
并在 docstring 里写清该站点的**坑位**(选择器、是否需要代理、是否需要登录)。
`docs/plans/` 里有前人对 10 家出版商踩坑的完整记录。

**打包 Windows 安装包**(需要 Python 3.10+;做安装包还需要 [Inno Setup 6](https://jrsoftware.org/isdl.php),
安装时选"仅当前用户"就够):

```bat
packaging\build.bat
```

产物在 `dist\`:`LiteratureHub-Setup-<版本>.exe`(安装包)和 `LiteratureHub\`(免安装的程序目录)。
版本号只写在 `packaging\VERSION` 一处。构建环境装在 `packaging\.venv-build`,不动你自己的 Python。
发版前把两个检查各跑一遍:

```bat
python packaging\smoke_test.py dist\LiteratureHub\LiteratureHub.exe
python packaging\installer_test.py dist\LiteratureHub-Setup-<版本>.exe
```

前者在临时目录里启动打包出的程序,实际导入文献并检索;后者真的安装一次、用一遍、再卸载
(仅当前用户,不需要管理员权限)。

---

## 许可与免责

- 代码以 **MIT** 许可发布,见 `LICENSE`。
- 本工具**只做本地索引与下载管理**,不提供任何文献内容,也不绕过付费墙与人机验证。
- 请遵守你所在机构与各出版商的服务条款;下载所得的文献版权归原作者与出版方所有。
- 使用在线检索/补全功能时,请遵守对应服务(Elsevier、Crossref、OpenAlex、MinerU 等)的
  使用条款与配额限制。
