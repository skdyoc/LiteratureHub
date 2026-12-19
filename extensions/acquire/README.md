# 热插拔获取链路(`extensions/acquire/`)

这个目录里的每个 `<名称>.py` 都是一条**获取链路**——回答「这一篇论文的 PDF 怎样弄到本地」。
**放进去就生效**(页面上点「↻」或刷新),改文件自动重载,删文件就消失;不用改项目代码,
不用重启服务。下划线开头的文件(`_xxx.py`)不算链路,可以放自己的辅助模块。

> 这里是数据根的一部分:源码运行时就是项目目录下的 `extensions/acquire/`,安装包(exe)版本
> 是 exe 旁边的同名目录。位置可在 `config.local.json` 用 `acquire.extensions_dir` 改。

## ⚠️ 先知道这一条

**这个目录里的文件会被当作 Python 代码执行**,权限和 LiteratureHub 本身一样(能读写你的文件、
能联网)。只放你自己写的、或者你读过的文件——包括 AI 生成的,放进来之前看一眼。

## 五分钟写一条

把下面的骨架存成 `extensions/acquire/<名称>.py`,把 `fetch()` 写成你需要的逻辑:

```python
"""我的获取链路:一句话说明它从哪里取 PDF。"""
from pathlib import Path

# 这个目录不在包里,所以一律用绝对导入(放在 lithub/acquire/chains/ 下也一样)
from lithub.acquire.base import AcquireChain, DOWNLOADED, NO_PDF, Switch


class Chain(AcquireChain):
    NAME = "my_chain"          # 稳定 id:^[a-z][a-z0-9_]*$,必须唯一(小写字母/数字/下划线)
    LABEL = "我的链路"           # 界面上显示的名字
    SUMMARY = "一句话说明:从哪里取、需要什么条件"
    NEEDS_BROWSER = False      # 需要浏览器就设 True(只是界面提示)
    # ORDER = 100              # 内置链路之间的排序;热插拔链路按文件名排在内置链路之后

    # 凡是「做 / 不做」「用哪个」的取舍都声明成开关,不要写死:声明了就会出现在页面
    # 「⚙ 设置」窗口的这个分组里,由用户自己决定。origin 写默认值的来历(不写数值)。
    SWITCHES = (
        Switch("acquire.options.my_chain.fast", "快速模式(少等一会儿)", False,
               group="我的链路", hint="开了会……;关了会……", origin="新加的可选项"),
    )

    def configured(self, cfg):
        """(是否可用, 说明)。不可用时写清楚缺什么、怎么补 —— 界面原样显示,
        框架也会拒绝启动这条链路(501),不让它假装成功。cfg.get("a.b.c") 读配置。"""
        return True, ""

    def open_batch(self, ctx):
        """整批开始前调用一次。会话、下载器这类整批共享的东西放
        ctx.slot(self.NAME) —— 不要放 self:链路实例是全局单例,可能同时跑着两个批次。"""
        pass

    def close_batch(self, ctx):
        """整批结束后调用一次(不论成败)。open_batch 里拿到的资源在这里释放;
        用 ensure_proxy 拿的代理,就在这里 release_proxy。"""
        pass

    def fetch(self, paper, workdir: Path, ctx) -> dict:
        """把 paper 这一篇的 PDF 弄到 workdir 里。

        paper 是 papers 表的一行(至少有 id / doi / title)。
        拿到了:  {"status": DOWNLOADED, "pdf_path": "<workdir 里的文件>", "via": "<来源>"}
        没拿到:  {"status": NO_PDF, "reason": "<给用户看的原因>"}
        """
        doi = (paper.get("doi") or "").strip()
        pid = int(paper["id"])
        fast = ctx.option("fast")      # 短名默认取键的最后一段;没声明过的开关读不到(KeyError)

        # 每次外部调用记一行账(服务名自定),页面上「用量」能看到
        # ctx.db.record_api_call("my_service", pid, "download")
        #
        # 发请求的写法(新写的请求默认不读环境代理——shell 里常有 HTTPS_PROXY):
        #   import requests
        #   sess = requests.Session()
        #   sess.trust_env = False
        #   r = sess.get(url, timeout=(5 if fast else 15, 120), stream=True)
        #
        # 两次请求之间检查 ctx.cancelled(),服务关闭 / 用户点「停止」时尽快返回:
        #   if ctx.cancelled():
        #       return {"status": "cancelled", "reason": "批次已停止"}
        _ = doi, fast
        return {"status": NO_PDF, "reason": "这条链路还没有实现下载逻辑"}
```

然后核对:打开 <http://127.0.0.1:8765/api/acquire/chains>,新链路出现在 `chains` 里、不在
`errors` 里。`errors` 里每条都带文件名和原因(语法错误、没有名为 `Chain` 的类、`NAME` 不合法、
与已有链路重名……),不会被悄悄跳过。页面上点「↻」后,下拉框里就有它了。

需要更完整的例子:项目里的 `lithub/acquire/chains/multisource.py`(多源下载的真实实现);
契约全文:`lithub/acquire/base.py` 开头的说明。

## 可以返回的状态

`fetch()` 返回 `{"status": ..., "reason": ...}`(失败时)或 `{"status": DOWNLOADED, "pdf_path": ..., "via": ...}`。

| 状态 | 什么时候用 |
|---|---|
| `DOWNLOADED`(`"downloaded"`) | 文件已经放进 `workdir`。`via` 写来源,进度条里显示 |
| `NO_PDF`(`"no_pdf_link"`) | 没有可用的 PDF(对方不给、地址都不是 PDF) |
| `NO_OA_VERSION`(`"no_oa_version"`) | 查得到线索,但所有来源都没给 |
| `NO_ACCESS`(`"no_access"`) | 对方明确表示没权限 |
| `NOT_CONFIGURED`(`"not_configured"`) | 跑到一半才发现缺配置 |
| `ERROR`(`"error"`) | 其它失败。`reason` 写清楚 |
| `"cancelled"` | `ctx.cancelled()` 为真 |

`reason` 会原样显示给用户,写「为什么」而不是「失败了」。`incomplete_pdf` / `wrong_document`
两个状态只由框架产生,链路不要返回。

## 链路必须自己遵守的

- **不碰数据库、不碰 `data/library/`**。只把文件放进 `workdir` 并返回它的路径;校验和入库
  由框架做。返回的文件不在 `workdir` 里,一律按错误处理。
- **不伪造成功**。拿不到就如实返回失败状态与原因;缺依赖、缺配置让 `configured()` 返回
  `False` 并写明怎么补。
- **不绕过人机验证与付费墙**。遇到验证页就返回失败,交给用户换别的链路。
- **批次状态不写进 `self`**,放 `ctx.slot(self.NAME)`(一个属于这条链路、这个批次的字典)。
- **每次外部调用记一行账**:`ctx.db.record_api_call(服务名, paper_id, 用途)`。框架不知道你
  调了谁,这一步只能由链路自己做。
- **密钥只在 `secrets/` 目录**,按 config 里的 `*_file` 路径读
  (`cfg.resolve_data_path(...)`),绝不写进代码;登记成 `kind="secret"` 的开关后,
  用户可以在「设置」窗口里直接填。
- **读不读环境代理,由用户决定**:新写的请求默认不读(`requests.Session()` 设
  `trust_env = False`——shell 里常有 `HTTPS_PROXY`,会把请求带出国、吃掉按 IP 授权的机构
  权限);但你复用的模块如果原本就读环境代理,**不要替用户改成不读**,声明一个开关让用户选。
- **需要代理时**:用项目配置的代理就用 `lithub.connectors.proxy.ensure_proxy(cfg)` 拿句柄、
  在 `close_batch()` 里 `release_proxy(handle)`(谁启动谁关闭)。复用别人模块里自带的
  「自动检测 / 启动 VPN」时保持它原样,要不要启用做成开关——那是用户的选择。
- 文件名不要以下划线开头;一个文件只定义一条链路(名为 `Chain` 的 `AcquireChain` 子类)。

## 开关:启用 / 禁用由用户决定

这是本项目的纪律(用户 2026-12-07 明确):**程序不替用户决定启用还是禁用**。链路里凡是会
影响行为的取舍——用哪个来源、超时多少、读不读环境代理、要不要自动启动 VPN——都声明成
`SWITCHES` 里的一个 `Switch`,链路里用 `ctx.option(短名)` 读:

```python
from lithub.acquire.base import AcquireChain, Switch

SWITCHES = (
    Switch("acquire.options.my_chain.use_mirror", "用镜像站", True,       # 布尔:开 / 关
           group="我的链路", hint="开了会……;关了会……", origin="原有行为"),
    Switch("acquire.options.my_chain.timeout", "请求超时(秒)", 60,         # 整数,可给范围
           group="我的链路", kind="int", min=5, max=600, origin="原有行为"),
)

def fetch(self, paper, workdir, ctx):
    if not ctx.option("use_mirror"): ...
    timeout = ctx.option("timeout")
```

- 声明过的开关**自动出现在页面的「⚙ 设置」窗口里**(按 `group` 分组),由用户自己勾,
  点「应用」立即生效(值存进 `config/config.local.json`);**没声明的读不到**(`KeyError`),
  所以取舍不可能被你悄悄写死。`kind` 可以是 `bool` / `int` / `float` / `str` / `choice` /
  `list` / `json` / `secret`,完整说明见 `lithub/settings.py` 开头;
- **默认值要保持原有行为**:复用别人现成的模块 / 下载器时,默认就是那个模块原本的行为,
  它已有的参数与能力一个都不删(只加可选参数,不传 = 原行为);你自己新加的可选能力默认关;
- `origin` 写默认值的来历,只用这几种说法:原模块行为 / 原有行为 / 原有配置项 /
  用户 YYYY-MM-DD 决定 / 新加的可选项。**不要把数值写进去**(界面上另有算出来的「默认 …」);
- 不要因为「不推荐」「有风险」就默认关掉某个能力:把后果写进 `hint`,让用户自己选。
  布尔开关再设 `quick=True` 的话,还会出现在发起前的询问弹窗里。

> 代码里读开关一律走 `ctx.option(...)`(或 `lithub.settings.value(cfg, switch)`),
> 不要 `cfg.get("键", 默认值)` 另写一份默认值——两处默认值会悄悄分叉。

## 框架替你做的

- **资格过滤**:已有 PDF、没有 DOI、被「记住这篇文献」、在「不可获取-无权限/需付费」分组里的
  论文不会交给链路;
- **统一过闸**(每条链路一视同仁,绕不开):文件在 `workdir` 内 → 完整的 PDF
  (`pdfcheck.is_complete`)→ 内容确为这一篇(DOI 或题名覆盖率,与 CDP 下载同一判据)→
  移到 `data/library/{标题}.pdf`、更新 files 与 `pdf_status`。不合格的文件被丢弃,**不入库**;
- **工作目录**:`data/downloads/p<文献ID>/`(短路径;出版商给的文件名可能很长);
- **进度与取消**:`/api/batch-progress/<批次ID>`,`fetch()` 里用 `ctx.report(pid, "状态")`
  可以发布实时提示;用户点「停止」或服务关闭后 `ctx.cancelled()` 变真;
- **收尾**:`close_batch()` 一定会在 `finally` 里被调用,哪怕 `fetch()` 抛了异常。

## 想自己跑整个批次?

整批语义复杂到需要自己编排时(例如像 CDP 那样带一块任务面板),把类属性设为
`EXECUTION = "chain"` 并实现 `run_batch(self, paper_ids, ui=None) -> dict`:立即返回
`{"batch_id": ..., "progress": ...}`,实际工作放到后台线程。这种链路**不经过**上面的过闸,
校验与入库要自己负责——除非确有必要,用默认的 `"framework"`(框架逐篇调用 `fetch()`)。

## 相关接口

| 接口 | 作用 |
|---|---|
| `GET /api/acquire/chains` | 全部链路(含 `configured` 与说明)、默认链路、加载错误 |
| `POST /api/acquire/batch` | `{"paper_ids": [...], "chain": "<NAME>"}` 跑一条链路 |
| `POST /api/acquire/batch/<批次ID>/cancel` | 停止一个正在跑的批次 |
| `GET /api/batch-progress/<批次ID>` | 进度(含每篇状态、来源 `sources`、被排除的 `rejected`) |

先走哪条、失败后换哪条由页面编排;接口每次只跑一条链路。
