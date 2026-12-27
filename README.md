# LiteratureHub

**2.4.0**　用中文条件保存智能分组，在 PDF 里摘录文字、框选图表并回到原页。AI 客户端可用本机只读 MCP 查询原文和批注。详见[版本说明](RELEASE_NOTES.md)。

> 本地文献管理系统 —— 类 NoteExpress 的轻量替代。非破坏索引、元数据规范化、
> PDF/Markdown 双资产、全文检索(含中文子串)、去重合并(可撤销)、引用导出、
> AI 助手与知识库问答。

文献信息和检索索引保存在本地 SQLite 库中，PDF、Markdown 和图片单独存放。扫描与导入保留原始文件。
需要无界面操作时，请看 [自动化接入](AUTOMATION.md)。安装、备份和换机步骤见 [使用与升级](USER_GUIDE.md)。
界面是 PySide6 桌面 **app 窗口**(`lithub/app/`,不依赖浏览器);原 HTML 浏览器前端已在
2.0-b1 移除。同一个本地服务同时提供规范的 `/api/v1` 与旧的 `/api` 兼容别名(旧前缀的响应带
`Deprecation` / `Sunset` 头)。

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
  - [7. 获取链路](#7-获取链路) ← **取 PDF 的方式、怎么关 Sci-Hub、怎么加一条链路**
  - [8. 设置窗口](#8-设置窗口) ← **所有开关都在这里改:启用 / 禁用由你决定**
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
| **PDF 获取** | 取 PDF 的方式是可插拔的「**获取链路**」,由你在界面上点选先走哪条:内置「多源下载」(开放获取 → Sci-Hub)、「多源下载(原模块)」与「浏览器下载」(CDP 驱动真实浏览器按**出版商插件**下载,内置 29 家);失败可自动换下一条,也能自己(或让 AI 照模板)加一条链路;遇到人机验证就暂停等人处理,不绕过;入库前校验 PDF 完整且确为本篇 |
| **桌面 app 窗口** | 唯一界面:独立的 PySide6 桌面窗口(不依赖浏览器);HTML 前端已删除(`--ui` 只接受 `app|none`) |
| **设置窗口** | 项目里每一个「启用 / 禁用 / 取哪个值」的取舍都在顶栏「**⚙ 设置**」里,**由你决定,程序不替你决定**。每项都标着默认值和这个默认值的来历(原有行为 / 原模块行为 / 你的决定 / 新加的可选项);点「应用」立即生效、不用重启;密钥直接填在窗口里,存进 `secrets/`,界面只显示打码后的样子 |
| **PDF → Markdown** | 接入 MinerU,转出的 Markdown 进库参与检索 |
| **AI 助手** | 摘要 / 要点 / 标签建议 / 单篇问答 / 全库知识库问答(任何 OpenAI 兼容端点,或本地 Ollama) |
| **如实报错** | 未配置的服务返回 501 并说明原因,**绝不伪造数据** |
| **命令行与诊断** | `python -m lithub <命令>`:version / doctor / search / paper / import / backup / restore / verify / repair / migrate / unlock / client / desktop / serve;全部支持 `--json`(stdout 恰好一个 JSON 文档),写命令支持 `--dry-run`;`doctor --json` 只读做 16 项检查 |
| **API v1 与认证** | 唯一 `v1_router` 同时挂到 `/api/v1`(OpenAPI)与 `/api`(`include_in_schema=False`);除 `/api/v1/health`、`/api/v1/version` 外都要求 Bearer token;owner 凭据由 Windows DPAPI 保护,外部客户端用 `lithub client create` 创建;统一错误体 `{error:{code,message,details}}` |
| **单写者与只读模式** | 写操作持 `data/.lithub.lock` 的 OS 文件锁(心跳 10s);只读命令与 doctor 用 `mode=ro` + `query_only` 连接,写者持锁时照常可用且不产生 sidecar |

---

## 快速开始

### 方式一　Windows 安装版

1. 核对此次发布的 SHA-256，运行 `LiteratureHub-Setup-<版本>.exe`，默认安装到 `%LOCALAPPDATA%\Programs\LiteratureHub`。本地构建的安装包未签名。
2. 从开始菜单打开 LiteratureHub。启动页会列出本机文献库，点击即可打开。也可新建、手动选择或从备份恢复。选择存储位置时，请将文献库放在程序目录以外。
3. 在「导入」中选择资料目录，在「任务中心」查看进度。需要更换库时，从「更多」进入「库管理」设置下次启动选项。
4. 本机命令行入口为安装目录中的 `lithub.exe`。运行 `lithub.exe selftest` 检查环境，运行 `lithub.exe serve --data-root "D:\MyLibrary"` 单独启动服务。图形入口 `LiteratureHub.exe` 不打开控制台。

安装向导为英文，应用界面为中文。安装版本身包含 Python 和 Qt。更新和卸载保留文献库及本机配置。
请在关闭软件并完成备份后更新。已有旧库时，请先阅读 [使用与升级](USER_GUIDE.md)。

### 方式二:从源码运行

#### 环境要求

- **Python 3.10+**(Anaconda 也可以)
- 一个 Chrome 或 Edge(只有"从出版商网站下载 PDF"用到;配置模板已预填标准路径,
  浏览器装在别处时见【下载后还需要准备什么】)

#### 三步跑起来

```bash
# 1) 依赖
pip install -r requirements.txt
#    (其中 PySide6 是桌面 app 窗口用的;Anaconda 环境也可以,程序会自己处理它的旧运行库)

# 2) 配置(可选但推荐):复制模板
cp config/config.example.json config/config.local.json
#    Windows: copy config\config.example.json config\config.local.json
#    然后按【配置详解】填你想启用的服务

# 3) 启动(默认打开桌面 app 窗口;旧入口 python -m lithub.desktop 仍可用)
python -m lithub
#    只起服务、不开界面:    python -m lithub --no-browser   (等同 --ui none)
#    全部命令与选项:        python -m lithub --help
#    只读诊断:              python -m lithub doctor --json
```

**Windows 用户**也可以直接双击 `start.bat`:它只选择可用的 Python 并运行
`python -m lithub desktop %*`(首次启动会创建配置、建库并打开 app 窗口)。脚本**不再自动安装依赖**;
缺包时入口会打印可操作的错误提示(`pip install -r requirements.txt`)。

> 首次启动会自动创建空的 `data/library.db`(SQLite),不需要任何初始化脚本。

---

## 下载后还需要准备什么

仓库里只有程序本身:数据库、文献、密钥、浏览器、代理都**不随仓库分发**。按下表备齐即可;
标"可选"的不准备也能正常使用,对应功能会如实提示"未配置"。

| 要准备的 | 什么时候需要 | 怎么准备 | 没有的话 |
|---|---|---|---|
| Python 3.10+ | 从源码运行时必需(安装包已自带) | python.org 或 Anaconda | 用安装包即可 |
| Python 依赖包 | 从源码运行时必需(安装包已自带) | `pip install -r requirements.txt`(从源码运行时自己装一次;`start.bat` 不再自动安装;桌面 app 窗口用的 PySide6 也在里面) | 启动时报缺模块并退出非零。缺 PySide6 时直接说明原因并退出 1,不会回退浏览器 |
| 一个 Chrome 或 Edge | 用「浏览器下载」链路从出版商网站下载 PDF 时(**界面本身不需要浏览器**:app 窗口不依赖它) | 安装浏览器即可;配置模板已预填 Chrome 的标准路径,装在别处才需要改 `connectors.cdp.chrome_path`(见下一小节) | 其余功能照常;「浏览器下载」链路显示未配置,多源下载与开放获取直链下载**不需要浏览器** |
| `config/config.local.json` | 想改默认行为时 | 不用自己建:首次启动会从 `config.example.json` 复制一份。**大部分选项直接在界面上改**(顶栏「⚙ 设置」,见【8. 设置窗口】),只有端口、数据库路径这类结构性的设置才需要手改这个文件 | 全部使用默认值 |
| 你自己的文献 | 想建文献库时 | 界面上「导入目录」,只读扫描,不动原文件 | 空库——仓库不带任何文献和数据库 |
| 机构订阅的登录态 | 下载需要订阅的论文时 | 在专用浏览器窗口里登录一次(见【4. 专用浏览器】) | 只能拿到开放获取的 PDF |
| Elsevier API Key | 可选 | <https://dev.elsevier.com> → `secrets/elsevier_api_key.txt`,或在「⚙ 设置 → 在线服务」里填 | 「在线搜索」提示未配置 |
| MinerU Token | 可选 | <https://mineru.net> → `secrets/mineru_token.txt`,或在「⚙ 设置 → 在线服务」里填 | 「批量转 Markdown」提示未配置 |
| AI 密钥,或本地 Ollama | 可选 | 任何 OpenAI 兼容服务 → `secrets/ai_api_key.txt`,或在「⚙ 设置 → AI 助手」里填;不想用云服务就装 Ollama,免密钥 | AI 摘要 / 问答提示未配置 |
| Unpaywall 邮箱 | 可选 | 在「⚙ 设置 → 多源下载 · 来源」里填(存进 `secrets/unpaywall_email.txt`),或设环境变量 `UNPAYWALL_EMAIL` | 自动改用 OpenAlex 探测开放获取 PDF |
| 代理程序(如 mihomo) | 可选 | 见【3. 代理 / mihomo】;代理内核和订阅要自备。**注意**:多源下载链路走到 Sci-Hub 时,默认会沿用 `literature_downloader` 模块原本的行为——自动检测本机代理,**检测不到就自动启动 `D:\mihomo\mihomo.exe`**;不想这样就在「⚙ 设置 → 多源下载 · 代理与 VPN」里关掉 | 浏览器下载:IOP 等必须走代理的出版商下不了,其余不受影响;多源下载:没有代理时 Sci-Hub 直连尝试(「多源下载(原模块)」那条按模块原本的规矩,没有代理就只用 Unpaywall) |

密钥文件的写法见【2. 可选服务与密钥】。

### 浏览器路径:`chrome_path`

配置模板里已经预填了 Chrome 在 Windows 上的标准位置,装了 Chrome 的机器不用改。
浏览器装在别处(或只用 Edge、绿色版、Chrome for Testing)时,把 `connectors.cdp.chrome_path`
改成它的实际路径。**`chrome_path` 留 `null` 时程序不会去找浏览器**,走「浏览器下载 (CDP)」链路
会直接报 `cdp is not configured. set connectors.cdp.chrome_path in config/config.local.json`
(只影响这一条链路;「多源下载」不需要浏览器)。常见安装位置如下:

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

安装版新建库的配置和密钥位于本机用户目录，具体位置见 [使用与升级](USER_GUIDE.md)。
源码版、便携版及旧库沿用库根目录下的配置与密钥。首次启动会创建本地配置，手动复制模板时请先确认目标文件不存在。

留 `null` 时程序不会去找浏览器**,走「浏览器下载 (CDP)」链路
会直接报 `cdp is not configured. set connectors.cdp.chrome_path in config/config.local.json`
(只影响这一条链路;「多源下载」不需要浏览器)。常见安装位置如下:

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

**大部分选项不用手改这个文件**:页面顶栏的「⚙ 设置」窗口里有全部开关(下载来源、Sci-Hub、
代理与 VPN、浏览器下载、AI、在线服务、导入),点「应用」会替你写回这个文件(先留一份
`config.local.json.bak-ui-<时间>` 备份)并立即生效,见【8. 设置窗口】。仍然要手改文件的只有
结构性的几项:端口与监听地址(`app.host` / `app.port`)、数据库路径(`database.path`)、
路径映射(`path_map`)、专用浏览器的资料目录与调试端口(`connectors.cdp.user_data_dir` /
`debug_port`)、热插拔链路目录(`acquire.extensions_dir`)。

---

### 2. 可选服务与密钥(`secrets/`)

**密钥一律放在 `secrets/` 目录**(该目录已 gitignore,只保留一份 `README.md` 说明)。
每个文件**只写一行原始值**,不要加引号或 `KEY=` 前缀。下表四个密钥也都可以直接在
「⚙ 设置」窗口里填——写进的就是这同一个文件,窗口里只显示打码后的样子(如 `sk***`,邮箱
显示 `s***@university.edu`),原文不会发到浏览器。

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

> **这是「浏览器下载」这套代理机制的规矩。** 多源下载链路走到 Sci-Hub 时,默认用的是
> `literature_downloader` 模块自己的做法(保持原样):检测不到代理就用 `D:\mihomo\mihomo.exe`
> 启动,**而且启动后不会自动关**,也不看这里的 `proxy` / `proxy_autostart`。想换成上面这套,
> 在「⚙ 设置 → 多源下载 · 代理与 VPN」里打开「使用项目里配置的代理」(批次结束时由本项目
> 关掉自己启动的内核);或者干脆关掉「检测不到时自动启动 Mihomo」。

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

都在 `connectors.cdp` 下,不配就是默认行为(`config.example.json` 里有同样的说明)。
**这一节的每一项都可以在界面上改**:「⚙ 设置 → 浏览器下载 (CDP)」,不用手改配置文件。

| 键 | 作用 |
|---|---|
| `proxy_domains` | 见上:只有名单内的域名走代理,其余直连 |
| `unobtainable_domains` | 你**人工**认定"拿不到 PDF"的出版商域名(按域名后缀匹配)。命中后不下载、不弹面板,批次里记为 `publisher_blocked`。这是人的决定,项目不会自动识别付费墙 |
| `doi_url_overrides` | `{"DOI 前缀": "站点 URL 模板"}`。个别期刊的 doi.org 记录损坏、但自家站点能打开,例如 `{"10.7527/": "https://hkxb.buaa.edu.cn/CN/{doi}"}`(`{doi}` 会替换成完整 DOI) |
| `domain_gate` | 批次首次进入某家出版商时,是否先暂停等你确认(默认 `true`) |

---

### 7. 获取链路

「这一篇的 PDF 怎样弄到本地」叫一条**获取链路**。取 PDF 不再只有一条写死的路:先走哪条、
失败后换哪条,由你在界面上选。

页面上方工具栏的下面有一栏「获取链路」:

| 控件 | 作用 |
|---|---|
| 下拉框 | 先走哪条链路。选择会记住,下次打开页面还是它;没配置好的链路名字后面标 `[未配置]`,鼠标悬停能看到原因 |
| **失败后换下一条** | 第一条链路没拿到的文献,自动交给其余链路(按下拉框里的顺序) |
| **每次发起前先问我** | 勾上后,每次点「批量获取全文 / 获取PDF」先弹窗让你选这一次走哪条;弹窗里还带着几个最常用的下载开关(Unpaywall / OpenAlex / Sci-Hub / 自动启动 Mihomo),在这里拨了点「开始」才保存 |
| **⚙ 下载选项** | 打开「⚙ 设置」窗口的下载分组:用哪些来源、Sci-Hub 的重试与超时、代理与 VPN、镜像列表——都由你决定(见【8. 设置窗口】) |
| **↻** | 重新扫描链路——往热插拔目录新放了文件时点它,不用重启服务 |

链路栏下方有一行橙色提示,如实写着当前链路会做的事(例如「检测不到代理时会自动启动
D:/mihomo/mihomo.exe」),不替你隐瞒。

内置三条:

| 链路 | 怎么取 | 需要 |
|---|---|---|
| **多源下载** | 纯 HTTP,不占浏览器、不需要人守着:Unpaywall(需邮箱)→ OpenAlex → MDPI 站点适配 → Sci-Hub | Sci-Hub 页面解析用到 `beautifulsoup4` / `lxml`(已列在 `requirements.txt`) |
| **多源下载(原模块 MultiSourceDownloader)** | 原样调用 `literature_downloader` 模块自带的编排(Unpaywall 优先,拿不到再 Sci-Hub),它的参数一个没改 | Unpaywall 邮箱(模块强制要求);Sci-Hub 步骤要有代理才会启用(模块原本的规矩);`PyYAML`、`psutil`(自动检测代理用) |
| **浏览器下载 (CDP)** | 用机构权限访问出版商网站,带任务面板;就是原来的 CDP 批量下载 | 一个 Chrome / Edge(见【4. 专用浏览器】) |

**不论哪条链路取回的文件,都要过同一道闸才入库**:文件必须在这篇的下载目录里、必须是完整的
PDF(末尾有 `%%EOF`)、内容必须确为这一篇(DOI 或题名覆盖率)。半截件、下错的论文一律丢弃,
不会入库。已有 PDF、没有 DOI、被「记住」或已归档到「不可获取-无权限/需付费」的文献不会交给
任何链路。每一步外部请求都记进「用量」(`api_usage`),来源(Unpaywall / OpenAlex / Sci-Hub …)
显示在进度条里。

**下载相关的全部选项都在界面上改**:每一项都是「⚙ 设置」窗口里的一个开关,窗口里标着
默认值和这个默认值的来历(见【8. 设置窗口】)。默认值的规矩是——**原有的行为默认不变,
新加的能力默认关**:

| 设置窗口里的一组 | 默认值怎么来的 |
|---|---|
| 多源下载 · 来源(Unpaywall / OpenAlex / MDPI 适配 / Sci-Hub / Unpaywall 邮箱) | Unpaywall、OpenAlex、MDPI 适配:原「批量获取全文」就开着;**Sci-Hub:接入并默认开启**,是 2026-12-07 当面定的 |
| 多源下载 · Sci-Hub(重试轮数、超时、镜像列表、提速开关) | 轮数 / 超时 / 镜像列表 = 原模块原本的值;几个提速开关是新加的可选项,**默认关** |
| 多源下载 · 代理与 VPN(沿用环境代理、自动检测代理、自动启动 Mihomo、固定代理地址、代理列表文件…) | 除「开放获取直链下载沿用系统代理」是原「批量获取全文」的行为(不读)之外,其余都是 `literature_downloader` 原模块原本的行为,**默认不变**;只有「使用项目里配置的代理」是新加的,默认关 |

仍然只在配置文件里的三个键(`config.local.json` 顶层的 `acquire` 对象):

```jsonc
"acquire": {
  "default_chain": "multisource",
  "fallback": true,
  "extensions_dir": "extensions/acquire"
}
```

| 键 | 作用 |
|---|---|
| `acquire.default_chain` | 界面第一次打开时下拉框默认选哪条(你在界面上改过之后,以界面记住的为准:这是使用习惯,不进配置文件,记在数据目录的 `data/app-ui.ini`) |
| `acquire.fallback` | 「失败后换下一条」的默认值 |
| `acquire.extensions_dir` | 热插拔链路目录,相对数据根(源码运行时是项目目录,安装版是所选文献库目录) |

**Sci-Hub 这一步的默认行为**(与 `literature_downloader` 模块原本的做法一致,没有替你改;
每一项都可以在「⚙ 设置」里改):

- 只有前面几步都没拿到时才会走到它,默认开启(法律与合规提示见文末【许可与免责】);
  不想用就在「设置 → 多源下载 · 来源」里把 Sci-Hub 关掉,多源下载只找开放获取版本,
  拿不到时如实写「Sci-Hub 已关闭」;
- **代理**:请求沿用系统与环境变量里的代理(`HTTP(S)_PROXY`);批次开始时自动检测本机上
  正在运行的代理(Mihomo / 系统代理 / 常见端口)并使用它;**检测不到代理时会自动启动 Mihomo**
  ——默认用 `D:\mihomo\mihomo.exe` 和 `D:\mihomo\config.yaml`(可用环境变量 `MIHOMO_EXE` /
  `MIHOMO_CONFIG` / `MIHOMO_PORT` / `MIHOMO_PROFILE_DIR` 改),启动后不会自动关闭。不想让它
  自动启动:在「设置 → 多源下载 · 代理与 VPN」里关掉「检测不到代理时自动启动 Mihomo」,
  或在发起前的弹窗里直接取消勾选。你也可以填固定的代理地址或代理列表 YAML 文件;
- **慢的时候**:默认按原模块的方式,把每个镜像都试到超时为止。嫌它慢,可以在
  「设置 → 多源下载 · Sci-Hub」里打开几个提速开关(**默认关**):单独设连接超时、直连时只试
  一轮、连不上的镜像冷却 10 分钟、两次请求之间的最小间隔、镜像答「没有这篇」就不再试其余镜像。
  其中「没有这篇」是按镜像页面上的文字判断的,未经联网核实,只在取不到 PDF 之后才看,
  判错也不会把文件当成成功。

**停止**:多源下载的进度弹窗里有「停止」——正在处理的一篇做完,其余不再获取。浏览器下载
用任务面板里的「结束整批」。

#### 自己加一条链路(或让 AI 帮你写)

链路是**一个 Python 文件**,框架会自动发现:

- **热插拔**:放到 `extensions/acquire/<名称>.py`,放进去就生效,改了文件自动重载,删掉就
  消失(点链路栏的 **↻**)。不用改项目代码、不用重启服务;
- **内置**:放到 `lithub/acquire/chains/<名称>.py`,随代码走。

文件里定义一个名为 `Chain` 的类,继承 `lithub.acquire.base.AcquireChain`。契约、硬规则和一份
可运行的骨架都在项目里,照着抄即可:

| 看什么 | 在哪 |
|---|---|
| 契约全文(链路要做什么、不能做什么、框架替你做了什么) | `lithub/acquire/base.py` 开头的说明 |
| 复制即用的模板 | `lithub/acquire/chains/_template.py` |
| 一个完整的真实例子 | `lithub/acquire/chains/multisource.py` |
| 热插拔目录里的速查 | `extensions/acquire/README.md` |

让 AI 写的时候,可以直接对它说:

> 读 `lithub/acquire/base.py` 的契约和 `lithub/acquire/chains/_template.py`,给我写一条获取链路,
> 放到 `extensions/acquire/<名称>.py`。它要从〈某个来源〉按 DOI 取 PDF。凡是「做 / 不做」
> 「用哪个」的取舍,都声明成开关让我在「设置」窗口里决定,不要写死。

写完打开 <http://127.0.0.1:8765/api/acquire/chains> 核对:新链路出现在 `chains` 里、且不在
`errors` 里(加载失败、`NAME` 不合法或重名都会写明原因,不会被悄悄跳过)。链路代码只负责
「把这一篇的 PDF 弄到下载目录」,校验和入库由框架统一做,链路绕不开。

⚠️ **`extensions/acquire/` 里的文件会被当作 Python 代码执行**,权限和本程序一样。只放你自己
写的、或你读过的文件。安装包(exe)版本里,链路只能用到安装包自带的第三方库。

对应的接口:`GET /api/acquire/chains`(链路列表与加载错误)、
`POST /api/acquire/batch`(`{"paper_ids": [...], "chain": "<NAME>"}`)、
`POST /api/acquire/batch/<批次ID>/cancel`。

链路自己也能带开关:在链路文件里用 `SWITCHES` 声明,它就自动出现在下面的设置窗口里
(写法见 `extensions/acquire/README.md`)。

---

### 8. 设置窗口

顶栏的「**⚙ 设置**」打开一个独立的小窗口(类似应用里的「设置」),**项目里所有「启用 / 禁用 /
取哪个值」的取舍都在这里,由你决定,程序不替你决定**:

- 左边是分组,右边是这一组的开关,共 8 组 42 项(2.0-b1 移除界面开关后):

| 分组 | 里面有什么 |
|---|---|
| 界面 | 点「打开PDF」时用什么看(app 内置阅读器 / 交给系统默认程序) |
| 多源下载 · 来源 | Unpaywall、OpenAlex、MDPI 站点适配各开不开;Sci-Hub 开不开;Unpaywall 邮箱 |
| 多源下载 · Sci-Hub | 重试轮数、请求超时、每下载多少篇重测一次代理、镜像列表,以及 5 个提速开关 |
| 多源下载 · 代理与 VPN | 沿用系统 / 环境变量里的代理、自动检测本机代理、检测不到时自动启动 Mihomo、固定代理地址、代理列表 YAML、是否必须有代理、是否用项目里配置的代理 |
| 浏览器下载 (CDP) | 首次进入出版商是否先等确认、拿不到 PDF 的出版商黑名单、DOI 前缀 → 站点地址、浏览器路径、浏览器下载用的代理与域名、按需自动启动代理内核 |
| AI 助手 | 服务商、接口地址、模型名、写入置信度、密钥 |
| 在线服务 | OpenAlex / Crossref 联系邮箱、MinerU 接口地址与 Token、Elsevier API Key |
| 导入与启动 | 导入时是否联网补全元数据、导入时复制文件还是只建索引 |

- **每一项都标着三样东西**:算出来的**默认值**、这个默认值的**来历**、你是不是**改过**。
  来历只有几种,如实写:「原有行为」「原模块行为」(= `literature_downloader` 原本的做法,
  默认保持不变)「原有配置项」「用户 2026-12-07 决定」「新加的可选项」(默认关)。
  鼠标悬停在「默认 …」上能看到完整的默认值。
  (HTML 前端已移除;启动时是否打开窗口用 `--ui app|none` / `--no-browser`,不是配置开关。)
- 底部三个按钮:**应用** = 写入并立即生效,窗口留着继续改;**保存** = 写入并关闭;
  **取消** = 放弃这次的修改(有还没应用的修改时会先问一句)。每项旁边有「恢复默认」,
  按 Esc 等于取消。在窗口里改了但还没应用的项,会挂一个「未应用」标记。
- **写到哪里**:开关写进 `config/config.local.json`(先自动留一份 `config.local.json.bak-ui-<时间>`,
  最多留 10 份);密钥写进 `secrets/` 下对应的文件。值改回默认时,这个键会从配置文件里删掉
  (配置文件只留与默认不同的项)。写完立刻生效,**不用重启服务**;每次改动在「任务」列表里
  留一行记录。
- **一项不合法就一项都不写**:例如把重试轮数填成 99(上限 20),点「应用」会被拦下,原因标在
  那一项下面,你改过的其它值原样留着,改好再点。
- **密钥**:直接在窗口里输入。界面只显示打码后的样子(`sk***`、`s***@university.edu`),
  原文不会发到浏览器,也不进配置文件和代码。「恢复默认」会把密钥文件改名留底
  (`.removed-<时间>`),不直接删。
- 链路栏的「⚙ 下载选项」和发起前询问弹窗里的「更多选项…」打开的都是这同一个窗口。
- **没放进窗口的配置**仍是手改配置文件:端口与监听地址、数据库路径、路径映射、专用浏览器的
  资料目录与调试端口、热插拔链路目录——这些在运行中改会出事或必须重启。另外「先走哪条链路」
  与「失败后换下一条」在链路栏上,不重复放。想把这些也做进窗口,提一句就行。

对应的接口(规范前缀 `/api/v1`,旧 `/api` 仍兼容):
`GET /api/v1/settings`(全部开关)、`POST /api/v1/settings`(`{"values": {"键": 值}}`,
响应里的 `applied` 是写成功的键、`rejected` 是没通过检查的键与原因)、
`POST /api/v1/settings/reset`(`{"keys": [...]}`)。

---

## 命令行、API v1 与认证(2.0-b1)

```bash
python -m lithub --help                 # 全部命令;无子命令 = 桌面 app 窗口
python -m lithub version --json         # product / api / schema / config / protocol
python -m lithub doctor --json          # 只读 16 项诊断(版本/数据根/配置/DB/schema/Qt/端口/代理/权限/磁盘/完整性/FTS/资产/旧视图/owner 凭据/锁)
python -m lithub search 关键词 --mode substring --json
python -m lithub paper 123 --json
python -m lithub import <目录> --no-enrich --json          # 写操作优先经运行中的服务,否则取写锁离线执行
python -m lithub backup|verify|restore|repair|migrate --check|--apply ...
python -m lithub client list|create|revoke|rotate|recover-owner ...
python -m lithub unlock --force         # 只在确认 OS 锁已释放后清理残留锁 JSON;活锁拒绝
python -m lithub serve --host 127.0.0.1 --port 8765
```

- **`--json`**:stdout 恰好一个 JSON 文档,日志/提示走 stderr;错误体为
  `{"ok":false,"error":{"code","message","details"}}`。**`--dry-run`**:只校验/预览,零写入。
  `--data-root DIR` 是通用隔离参数,所有命令(含 `desktop`、无子命令默认入口)都会使用它,
  不会回落到默认项目根。
- **退出码**:0 成功 / 1 失败 / 2 用法 / 3 锁或服务冲突 / 4 安全闸拒绝 / 5 目标不存在 /
  6 未配置或缺依赖(2.0-b2 的 `acquire`、`task`、`tool` 命令已实现)。
- **单写者锁**:`data/.lithub.lock`(JSON 字段 `version,boot_id,pid,process_start_utc,hostname,user,app_version,started_at,last_heartbeat,mode`),
  **OS 文件锁是权威**,JSON 只是展示;心跳 10s;释放时在仍持锁时清空 JSON。锁被活进程持有时,
  写命令拒绝并显示持有者 PID/主机/启动时间;只读命令(version/doctor/search/paper/verify/
  migrate --check/client list)照常工作(`mode=ro`+`query_only`,有 WAL sidecar 时只在私有副本上恢复)。
- **API v1**:`/api/v1/...` 为 OpenAPI 里的唯一前缀;旧 `/api/...` 是同一路由的兼容别名
  (不进 OpenAPI,响应带 `Deprecation` / `Sunset` / `Link: <...>; rel="successor-version"`,
  调用记录里不含查询串与 token)。统一错误体 `{error:{code,message,details}}`。
- **认证**:除 `GET /api/v1/health`、`GET /api/v1/version` 与 `/proxy.pac` 外,所有 `/api/v1`
  与 `/api` 都要 `Authorization: Bearer <token>`。`api_clients` 表只存 token 的 SHA-256;
  owner 凭据(`desktop_owner`/`cli_owner`)存在 `secrets/owner_credential.dpapi`
  (Windows DPAPI 加密,明文 token 不落盘、不进日志)。外部客户端用
  `python -m lithub client create --name 名字 --scopes read`(token 只显示一次)。
  scope:`read` / `tools:read` / `tools:write` / `tools:confirm` / `admin`(GET 需 `read`,
  写操作需 `admin`,客户端管理仅 owner)。数据库里已有 owner 记录但凭据文件缺失/损坏时
  **不会静默重建**:`doctor` 报错,需在服务停止、无写锁、真实 TTY 下运行
  `python -m lithub client recover-owner` 并输入确认词恢复。
- **真实库保护**:`backup/restore/verify/repair/migrate` 以及离线 `client create/revoke/rotate`
  默认拒绝真实 `data/library5r.db`,只有显式 `--allow-real-data` 才放行;`client list` 始终只读。
  真实库迁移仍须按人工确认步骤单独执行。已有的 schema v2
  库若缺少 `api_clients` 表,`migrate --check` 报 `needs_v2_api_clients_patch`,
  `migrate --apply` 会先备份再显式补表。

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
8. **获取 PDF** —— 在上方「获取链路」一栏选先走哪条(默认「多源下载」,失败再转浏览器,
   见【7. 获取链路】)。单篇用文献页的「获取PDF」;多篇勾选后点「批量获取全文」;
   「CDP批量下载」是直达浏览器下载的快捷方式(仅限文献类且没有 PDF 的条目,单批最多 500 篇)。
   需要你处理时,任务面板会暂停并说明原因;多源下载的进度条里有「停止」。
9. **⚙ 设置** —— 所有开关都在这里:用哪些下载来源、Sci-Hub 开不开、要不要自动启动代理、
   AI 用哪家、各个密钥……每项标着默认值和它的来历,点「应用」立即生效(见【8. 设置窗口】)。

左侧是按年份/分组/标签的浏览树;搜索框支持中英文与中文子串。

---

## 目录结构

```
LiteratureHub/
├── lithub/                    # 后端(FastAPI + SQLite)
│   ├── main.py                #   v1_router(/api/v1 规范 + /api 旧别名)、批处理编排、lifespan
│   ├── core/                  #   ★ bootstrap.py(唯一 AppContext)/ lock.py(OS 写锁 + WriteLease)
│   ├── api/                   #   errors.py(统一错误体)/ middleware.py(Bearer + Deprecation)
│   ├── auth/                  #   clients.py / owner.py / dpapi.py / scopes.py
│   ├── services/              #   领域服务(papers/assets/merge/library/settings/importing/maintenance)
│   ├── cli.py + __main__.py   #   ★ python -m lithub 命令(serve/desktop/doctor/search/import/...)
│   ├── doctor.py              #   只读 16 项诊断
│   ├── migrations/            #   schema v1→v2 显式迁移(备份优先)与只读 check
│   ├── db.py                  #   数据库 schema 与访问层(open_read/open_write,唯一数据源)
│   ├── importer.py            #   非破坏导入器
│   ├── scanner.py             #   异构目录树扫描
│   ├── extract.py             #   本地元数据提取
│   ├── classify.py            #   文献类型判定
│   ├── citations.py           #   BibTeX / GB-T 7714 导出
│   ├── mdrender.py            #   白名单安全 Markdown 渲染
│   ├── managed_v2.py          #   托管库(标题命名、长路径、幂等)
│   ├── pdfcheck.py            #   PDF 完整性判定(下载校验与转 MD 共用)
│   ├── config.py              #   配置加载与 path_map 解析
│   ├── settings.py            #   ★ 开关登记处:「⚙ 设置」窗口里的每一项
│   ├── desktop.py             #   桌面启动入口(取写锁/首跑导入/起服务/开窗口;--selftest)
│   ├── app/                   #   ★ 桌面 app 窗口(PySide6 / Qt 6,唯一界面)
│   │   ├── qtsetup.py         #     导入 PySide6 之前的环境准备(旧 ICU、旧 VC++ 运行库)
│   │   ├── api.py / paths.py  #     HTTP 客户端(传输层可替换)/ 全部接口路径
│   │   ├── features.py        #     功能登记表(解析到真实实现并由 test_app_parity 核对)
│   │   ├── logic/             #     纯 Python:文案、筛选、链路编排、设置草稿、轮询
│   │   └── ui/ + gui.py       #     主窗口、各面板、各弹窗;入口
│   ├── acquire/               #   ★ 获取链路框架:取 PDF 的方式可插拔、可点选
│   │   ├── base.py            #     链路契约(新增一条链路只需读它)
│   │   ├── registry.py        #   发现内置链路与热插拔链路
│   │   ├── runner.py          #   逐篇取 → 统一校验 → 入库
│   │   └── chains/            #     内置链路:multisource.py / multisource_module.py /
│   │                          #              cdp.py / _template.py
│   └── connectors/            #   外部服务适配
│       ├── proxy.py           #     代理按需启停(所有权原则)
│       ├── cdp.py             #     浏览器 CDP 下载核心
│       ├── literature_downloader/  # ★ literature_downloader 模块(Unpaywall 查询、
│       │                      #     Sci-Hub 下载、代理管理、VPN 检测、多源编排),原样收入
│       └── cdp_publishers/    #     ★ 每家出版商一个插件文件
├── scripts/                   # 首次启动、迁移、mihomo 准备、打开登录浏览器、downloader_cli.py
├── tests/                     # pytest 套件
├── packaging/                 # Windows 打包(PyInstaller + Inno Setup)
├── config/                    # 配置模板
├── secrets/                   # 凭据(不入库,只留说明)
├── tools/mihomo/              # 代理内核与订阅(不入库,只留说明)
├── extensions/acquire/        # ★ 你自己的热插拔获取链路(放进去即生效)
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
6. **不替用户决定** —— 凡是「启用还是禁用」「用哪个」「取多少」的取舍,都做成
   `lithub/settings.py` 里的一个开关,由用户在「⚙ 设置」窗口里决定;**不在代码里写死,
   也不因为「不推荐」就默认关掉**。默认值的规矩:原有行为默认不变(包括沿用的第三方模块
   原本的行为),新加的能力默认关;每个开关都写明默认值的来历,界面照实显示。

---

## 常见问题

**Q: 下载的 PDF 呢?我看界面说成功,但文件在哪?**
A: 落在 `data/library/`(v2 资产按内容寻址/旧版托管副本),这是正本;`data/downloads/p<文献ID>/` 只是
下载暂存。数据库在 `data/library.db`(本工作区为 `data/library5r.db`),备份时还要包含托管附件，外部引用需要单独留存。

**Q: 「获取链路」下拉框里没有我刚放的链路文件 / 提示「有获取链路没加载成功」。**
A: 点链路栏的 **↻**。还是没有就运行 `python -m lithub doctor --json` 或用
`GET /api/v1/acquire/chains` 看 `errors`:文件名后面跟着原因——语法错误、没有定义名为 `Chain` 的类、`NAME` 不合法
(只能是小写字母、数字、下划线)或与已有链路重名。文件要以 `.py` 结尾、放在
`extensions/acquire/` 下,下划线开头的文件不算链路。详见【7. 获取链路】。

**Q: 多源下载会不会自己把我的代理(Mihomo)启动起来?**
A: 默认会——这是沿用 `literature_downloader` 模块原本的做法:走到 Sci-Hub 那一步时,先找
本机正在运行的代理,**检测不到就启动 `D:\mihomo\mihomo.exe`**,而且启动后不会自动关。
这是不是你想要的由你决定:不想让它自动启动,在「⚙ 设置 → 多源下载 · 代理与 VPN」里关掉
「检测不到时自动启动 Mihomo」(发起前的询问弹窗里也有这个开关);链路栏下方一直写着这条提示。

**Q: 在「⚙ 设置」里点了「应用」,有一项没保存上,下面出现一行红字。**
A: 那一项的值没通过检查(比如超出范围、不是合法的 JSON),红字就是原因。设置是**整批生效**
的:有一项不合法就一项都不写,你改过的其它值原样留着,把这一项改好(或点「恢复默认」)再点
「应用」。想先不管它,就点「取消」放弃这次的修改——有还没应用的修改时它会先问一句。

**Q: 「设置」窗口里的「默认 …」和「已修改」是什么意思?**
A: 「默认 …」是这一项不改时的取值,由程序算出来;它后面那个标签写的是**这个默认值从哪来**
(原有行为 / `literature_downloader` 原模块行为 / 你 2026-12-07 的决定 / 新加的可选项)。
「已修改」表示 `config.local.json` 里写着一个与默认不同的值——是你(或以前的你)改过的。
「恢复默认」把这一项的值从配置文件里删掉,回到默认行为。

**Q: 哪些配置不在「设置」窗口里?**
A: 端口与监听地址、数据库路径、路径映射(`path_map`)、专用浏览器的资料目录与调试端口、
热插拔链路目录——这些在运行中改会出事或必须重启,仍在 `config/config.local.json` 里手改
(见【配置详解】)。先走哪条链路、失败后换不换下一条,在链路栏上。2.0-b1 起已移除
「启动后打开哪个界面」与「自动打开浏览器」两个旧配置键(现有 `config.local.json` 里的旧键会被忽略,不会自动清理)。
想把这些也做进窗口,提一句就行。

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
  (不想被问,在「⚙ 设置 → 浏览器下载 (CDP)」里关掉「首次进入每个出版商域名时暂停等确认」,
  或设 `connectors.cdp.domain_gate: false`);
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
| ⛔ `publisher_blocked` | 域名在 `unobtainable_domains` 名单里 | 想尝试就在「⚙ 设置 → 浏览器下载」的黑名单里删掉它 |
| ⚠️ `no_pdf_link` / 🔒 `no_access` | 页面上没有 PDF 入口 / 出版商只给 Purchase 或 Rent | 多半需登录或无权限,重试无用 |
| 🚫 `delivery_rejected` | 出版商**拒绝投递**(如 Elsevier 的 CPE00002):文章页有入口,但 PDF 请求被拒 | 不是缺插件也不是无权限,稍后重试本篇 |
| 🚫 `wrong_document` | 下载到的 PDF **不是这一篇**(常见于文章已下架、页面只剩"推荐文献") | 已拦截、未入库;到窗口里确认这篇还能不能拿到 |
| 🌐 `site_unreachable` | 浏览器根本没打开站点(网络 / DNS / 超时) | 重试或稍后再试,不需要写插件 |
| ⏳ `human_verify` / `verification_required` | 等你在窗口里过验证 / 验证超时 | 在 Chrome 窗口处理完点「重试本篇」 |
| ⚠️ `no_oa_version` | 多源下载没拿到:没有开放获取版本,Sci-Hub 也没有或已关闭(原因跟在状态后面) | 勾了「失败后换下一条」会自动转下一条链路;否则换链路再试 |
| ⚠️ `incomplete_pdf` | 取到的 PDF **不完整**(传输被中断),已丢弃、未入库 | 重试这一篇 |
| ⚙️ `not_configured` | 这条链路没配置好(缺依赖、缺密钥文件等) | 按状态后面的提示补齐,见【7. 获取链路】 |
| ✅ `already_available` | 跑到它时已经有 PDF 了 | — |

(后四种只出现在「多源下载」这类纯 HTTP 链路的进度条里。)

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
国外出口就会中途被断开。转换客户端**不读环境代理**。通过 `start.bat` 或桌面入口启动时，
程序会在内存中保留启动时的代理地址，随后清空进程的代理环境变量。只有允许读取环境代理的
下载会话才使用这份副本。自己用 uvicorn 启动时，请不要在带代理变量的终端里起服务。

**Q: 多源下载一直停在 Sci-Hub，怎样确认请求走了哪个代理？**
A: 在进度列表里查看当前篇的请求序号、目标主机和代理地址或「直连」。下载器选定的代理优先于环境代理。
全部请求连接失败时，任务详情会显示最后一次的连接方式和错误类型。批次结束后可在
`data/cdp_batch_errors.log` 中按批次号查找失败记录。停止批次时仍会等待当前篇结束，
汇总里的「未开始」指当前链路尚未执行的篇数。

**Q: 中文检索搜不到。**
中文检索可直接输入词的一部分。一至两个字符按已索引文本匹配，三个及以上字符使用 FTS5 trigram 索引。桌面端自动识别中文，CLI 可使用 `search "风机" --mode substring --json`。

**Q: 我导入后原文件会被动吗?**
A: 不会。扫描是只读的,导入(`manage_files: copy`)只是把文件**复制**进 `data/library/`。
把 `manage_files` 改成 `reference` 则连复制都不做,只索引(在「⚙ 设置 → 导入与启动」里改)。

**Q: 能不能不装浏览器就用?**
A: 可以。默认的 app 窗口本身不依赖浏览器;索引、检索、去重、引用、导入等全部功能都不需要浏览器;
取 PDF 里只有「浏览器下载 (CDP)」这条链路需要它,「多源下载」(开放获取直链与 Sci-Hub)不需要。

**Q: 原来的 HTML 浏览器前端呢?**
A: 2.0-b1 已彻底删除 HTML 前端目录与静态服务,界面只有桌面 app 窗口。
旧的 `--ui` 浏览器取值会以退出码 2 拒绝并提示用 `--ui app|none`;只起服务不开窗口用
`--ui none` 或兼容旧参数 `--no-browser`。公开 API 仍在 `/api/v1`(旧 `/api` 兼容别名带
`Deprecation`/`Sunset` 提示)。

**Q: 提示「打不开 app 窗口」,或者窗口没有出来。**
A: 最常见的原因是没装 PySide6——从源码运行的,执行 `pip install -r requirements.txt`。
启动时会说明具体原因并以退出码 1 结束;**不会回退到 HTML 前端**(前端已移除)。
还有疑问就运行 `python -m lithub selftest`(旧参数 `--selftest` 仍可用;安装包是
`lithub.exe selftest`),看 `gui` 那一行:它写着 PySide6 / Qt 的版本,以及为了
让 Qt 能在这台机器上导入,程序做了什么、有没有没做成的。

**Q: 点「保存修改」报错,后面跟着 (500)。**
A: 已知问题,出在后端:**笔记框是空的时候**,后端会把这次保存
拒绝掉。其实排在前面的字段(标题、年份、期刊……)已经存上了,只是界面报错、没有刷新——
重新点一下这篇文献就能看到。临时办法:在笔记框里填一点内容再保存。要彻底解决需要改后端的
一行(`db.py` 里清空 `notes` 的写法),目前还没改。

**Q: 关掉 app 窗口之后,进程要过两秒左右才结束,是卡住了吗?**
A: 不是。关窗口时程序会请后台服务自己收尾(取消正在跑的批次、关掉专用浏览器),这一套大约
两秒;等它做完程序才退出,最长等 35 秒,等不完就强制停。如果窗口是附着到一个本来就在运行的
服务上开的(第二次启动),关窗口只关窗口,不动那个服务。

---

## 开发

```bash
# 测试(不需要网络,用临时目录与合成文献树)
python -m pytest tests -v

# 新增一个出版商下载插件
#   1) 读 lithub/connectors/cdp_publishers/_base.py 了解契约与三个流程模板
#   2) 复制一个同类插件(如 springer.py / aiaa.py)改成你的选择器
#   3) 在 tests/test_cdp_publishers.py 里加一条域名解析用例

# 新增一条获取链路(取 PDF 的方式)
#   1) 读 lithub/acquire/base.py 的契约(链路只负责把文件弄到下载目录,校验与入库归框架)
#   2) 复制 lithub/acquire/chains/_template.py;内置链路放 chains/,热插拔的放
#      extensions/acquire/(不用重启,GET /api/acquire/chains 里能看到加载错误)
#   3) 内置链路在 tests/test_acquire_chains.py 里加一条用例

# 新增一个开关(凡是「做 / 不做」「用哪个」的取舍都要做成开关,不要写死)
#   1) 在 lithub/settings.py 的 BUILTIN 里加一个 Switch(链路的开关写在链路的 SWITCHES 里):
#      key、界面名、默认值(= 保持原样的那个)、hint、group、origin(默认值的来历,不写数值)
#   2) 代码里用 cfg.get("键") 读它;链路里用 ctx.option("短名")
#   3) tests/test_settings.py:默认值不许悄悄变、没有读取处的开关会被拦下
```

**测试套件不会联网,也不会启动你的代理**:`tests/conftest.py` 把原模块的代理探测与
Mihomo 启动整体换成了假实现,所以在本机上跑测试是安全的。

**加插件的关键**:文件头用 `VERIFIED` 标注验证状态(`verified-live` / `pending`),
并在 docstring 里写清该站点的**坑位**(选择器、是否需要代理、是否需要登录)。
`docs/plans/` 里有前人对 10 家出版商踩坑的完整记录。

**桌面 app 窗口(`lithub/app/`)的护栏**:

```bash
#   1) 新功能实现在 lithub/app/ui/ 等;接口路径写进 lithub/app/paths.py
#   2) 在 lithub/app/features.py 登记一行(功能名 -> "模块:对象")
#   3) tests/test_app_parity.py 核对每个 app 接口都是真实路由、每项功能可解析并被调用
#   界面用例写在 tests/test_app_gui.py:Qt 用离屏平台,不开真窗口、不开端口、不联网
```

**2.0-b1 的架构护栏**:`tests/test_architecture.py` 静态禁止白名单外的模块直接
`sqlite3.connect`,并检查 `import lithub.main` 不打开真实库;`tests/test_lock.py` 覆盖
OS 锁/只读模式/写租约;`tests/test_auth.py` 覆盖 Bearer、scope、DPAPI 与恢复;
`tests/test_api_v1.py` 覆盖双挂载、Deprecation 头与统一错误体;`tests/test_cli.py`
覆盖 CLI 命令、退出码、`--json` 与 `--dry-run`。

**打包 Windows 安装包**(使用 CPython 3.10 x64;做安装包还需要 [Inno Setup 6](https://jrsoftware.org/isdl.php),
安装时选"仅当前用户"就够):

```bat
packaging\build.bat
```

产物在 `dist\`:`LiteratureHub-Setup-<版本>.exe`(安装包)和 `LiteratureHub\`(免安装的程序目录)。
版本号只写在 `packaging\VERSION` 一处。构建环境装在 `packaging\.venv-build`,不动你自己的 Python。
带着 Qt(桌面 app 窗口),程序目录约 156 MB、安装包约 49 MB。发版前把两个检查各跑一遍:

```bat
python packaging\smoke_test.py dist\LiteratureHub\LiteratureHub.exe
python packaging\installer_test.py dist\LiteratureHub-Setup-<版本>.exe
```

前者在临时目录验证便携版的启动、认证、导入、检索和重启。后者仅在没有已有安装的 Windows 上运行，
在临时用户配置中安装、启动桌面程序、用命令行导入、卸载并重新安装，核对数据库和文献。
构建依赖锁定在 packaging/requirements-build.lock，测试依赖见 packaging/requirements-test.lock。
用 LITHUB_BUILD_PYTHON 指定构建解释器，LITHUB_ISCC 指定 Inno Setup 编译器路径。

⚠️ 在 Anaconda 环境上打包有一个坑:PyInstaller 读不到 Qt 的库信息时**只警告一声,照样打出一个
没有 Qt 的包**(程序能启动,但永远不出窗口)。请一律用 `packaging\build.bat` 打包——它把
`packaging\build-site\` 放进 `PYTHONPATH`,让构建过程的每个进程都先把 Qt 的前置条件摆平;并且
`LiteratureHub.spec` 里有道闸,打出来的包里没有 Qt 库就直接中止。

---

## 许可与免责

- 代码以 **MIT** 许可发布,见 `LICENSE`。其中 `lithub/connectors/literature_downloader/`
  (Unpaywall 查询、Sci-Hub 下载、代理管理、VPN 检测与多源编排)源自独立的
  `literature_downloader` 模块,以 Apache-2.0 收入,原文件头保留;**模块已有的功能与参数
  一个没删**,只是在「设置」窗口里给你开关。
- 本工具**只做本地索引与下载管理**,自己不提供任何文献内容,**不绕过付费墙与人机验证**:
  出版商网站一律用你自己的机构权限访问,遇到验证就停下来等你处理。
- **关于 Sci-Hub,请务必了解**:「多源下载」链路在找不到开放获取版本时,默认会再向 Sci-Hub
  镜像请求一次。Sci-Hub 上的文献多为受版权保护的内容,它在许多国家和地区属于侵权站点,
  使用它可能违反你所在机构的规定或当地法律。**是否使用由你自行判断并承担相应责任。**
  不想用就在「⚙ 设置 → 多源下载 · 来源」里把 Sci-Hub 关掉(或设
  `connectors.scihub.enabled: false`),之后多源下载只找开放获取版本(见【7. 获取链路】);
  也可以在界面上把「失败后换下一条」关掉、只走「浏览器下载」。
- 请遵守你所在机构与各出版商的服务条款;下载所得的文献版权归原作者与出版方所有。
- 使用在线检索/补全功能时,请遵守对应服务(Elsevier、Crossref、OpenAlex、Unpaywall、MinerU
  等)的使用条款与配额限制。
