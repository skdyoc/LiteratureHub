"""获取链路(AcquireChain)契约 —— 新增一条 PDF 获取方式时唯一需要读的文件。

一条「获取链路」只回答一个问题:**这一篇论文的 PDF 怎样弄到本地**。
先走哪条、失败后换哪条由用户在页面上选;编排、校验、入库、进度都在框架里
(``lithub/acquire/runner.py``),链路代码不碰。

新增一条链路
------------
1. 复制 ``lithub/acquire/chains/_template.py``;
2. 放到下面两处之一:
   - ``lithub/acquire/chains/<名称>.py`` —— 内置链路,随代码走(打包后要重新构建);
   - ``<数据根>/extensions/acquire/<名称>.py`` —— 热插拔链路,放进去即生效,改文件
     自动重载,删文件即消失(数据根:源码运行时是项目目录,打包后是 exe 所在目录)。
3. 文件里定义一个名为 ``Chain`` 的类,继承 ``AcquireChain``,填好类属性并实现钩子;
4. 打开 ``GET /api/acquire/chains`` 确认它出现且不在 ``errors`` 里;内置链路再往
   ``tests/test_acquire_chains.py`` 加一条用例。

开关:启用 / 禁用一律由用户决定
------------------------------
这是本项目的纪律(用户 2026-12-07 明确):**程序不替用户决定启用还是禁用。**
链路里任何会影响行为的取舍——用哪个来源、读不读环境代理、要不要自动启动 VPN、
超时与重试——都要声明成 ``SWITCHES`` 里的一个 ``Switch``,用 ``ctx.option(名字)`` 读::

    from lithub.acquire.base import AcquireChain, Switch

    class Chain(AcquireChain):
        NAME = "my_chain"
        SWITCHES = (
            Switch("acquire.options.my_chain.fast_mode", "快速模式", False,
                   group="我的链路", hint="开了会……;关了会……", origin="新加的可选项"),
        )

        def fetch(self, paper, workdir, ctx):
            if ctx.option("fast_mode"): ...

- 声明过的开关自动出现在 app 的「设置」窗口里(按 ``group`` 分组),由用户自己勾;
  **没声明的开关读不到**(``ctx.option`` 抛 KeyError)——所以它不可能被你悄悄写死;
- 默认值(``Switch.default``)要保持原有行为:复用别人现成的模块 / 下载器时,默认就是
  那个模块原本的行为;你自己新加的可选能力默认关。拿不准就选「保持原样」;
- **复用别人的模块时,它已有的函数、参数、能力一个都不删**:只允许加可选参数
  (不传 = 原行为);要不要用某个能力,给用户开关,不替用户关;
- 不要因为「不推荐」「有风险」就在代码里默认关掉某个能力:把后果写进 ``hint``,
  在 ``origin`` 里写清默认值的来历,让用户自己选。``origin`` 只写来历
  (原模块行为 / 原有行为 / 原有配置项 / 用户 YYYY-MM-DD 决定 / 新加的可选项),
  不要把数值写进去——界面上另有按 ``default`` 算出来的「默认 …」;
- 值存在 ``config/config.local.json``(键 = ``Switch.key``),页面保存后立即生效。

链路代码必须自己遵守的部分
--------------------------
- **不碰数据库、不碰 data/library**:把取到的文件放进 ``workdir`` 并返回路径,入库由
  框架做。链路返回的文件若不在 ``workdir`` 内,一律按错误处理。
- **不伪造成功**:拿不到就如实返回失败状态与原因;缺依赖、缺配置让 ``configured``
  返回 False 并写明怎么补(界面原样显示)。
- **不绕过人机验证与付费墙**:遇到验证页就返回失败,交给用户换别的链路。
- **批次状态不写进 self**:链路实例是全局单例,同一时刻可能有两个批次在用它。
  整批共享的东西(会话、下载器)放 ``ctx.slot(self.NAME)``。
- **每次外部调用记一行账**:``ctx.db.record_api_call(service, paper_id, purpose)``。
  框架不知道你调了谁,所以这一步只能由链路自己做。
- 密钥只在 ``secrets/`` 目录,按 config 里的 ``*_file`` 路径读,绝不写进代码。
  也可以把它登记成 ``kind="secret"`` 的开关,用户就能在「设置」窗口里直接填。
- **读不读环境代理也是用户的取舍**:新写的请求默认不读
  (``requests.Session()`` 设 ``trust_env = False``——shell 里常有 ``HTTPS_PROXY``,
  会把请求带出国、吃掉按 IP 授权的机构权限);但复用别人模块原本就读环境代理的行为时,
  **不要替用户改成不读**:登记一个开关(如多源下载的「沿用系统与环境变量里的代理」)。
- 用到项目配置的代理时用 ``lithub.connectors.proxy.ensure_proxy(cfg)`` 拿句柄、在
  ``close_batch`` 里 ``release_proxy``;自己拉起的进程必须自己关(用户的模块自己
  启动的 VPN 不在此列——那是用户的模块、用户的选择,要不要让它自动启动同样由开关决定)。

框架替每条链路做的部分
----------------------
- 资格过滤:已有 PDF、没有 DOI、被「记住这篇文献」、在归档分组里的论文不会交给链路;
- 校验:文件必须是完整的 PDF(``pdfcheck.is_complete``),且内容确为这篇(DOI 或题名
  覆盖率,同 CDP 下载的判据);不合格的文件被丢弃,**不入库**;
- 入库:移到 ``data/library/{标题}.pdf``,更新 files 与 pdf_status;
- 进度与取消:``/api/batch-progress/{batch_id}``;用户点「停止」
  (``POST /api/acquire/batch/{batch_id}/cancel``)或服务关闭后 ``ctx.cancelled()``
  变 True,链路应在两次请求之间检查它并尽快返回。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..settings import Switch  # noqa: F401  (链路作者从这里导入;定义在 lithub/settings.py)

#: 链路的执行方式
FRAMEWORK = "framework"   # 框架逐篇调用 fetch(),校验/入库/进度全由框架做
CHAIN = "chain"           # 链路自己跑整批(run_batch),用于整批语义复杂的链路(CDP 的任务面板)

#: framework 型链路可以返回的状态。downloaded 之外的都表示「这一篇没拿到」。
DOWNLOADED = "downloaded"
NO_PDF = "no_pdf_link"          # 没有可用的 PDF(对方不给、地址都不是 PDF 等)
NO_OA_VERSION = "no_oa_version"  # 查得到线索,但所有来源都没给 PDF(多源下载用)
NO_ACCESS = "no_access"         # 对方明确表示没权限
NOT_CONFIGURED = "not_configured"
CANCELLED = "cancelled"
ERROR = "error"
#: 只由框架产生,链路不要返回
INCOMPLETE_PDF = "incomplete_pdf"
WRONG_DOCUMENT = "wrong_document"


class ChainContext:
    """一个批次的共享句柄:框架建一次,传给该批次里链路的每个钩子。"""

    def __init__(self, cfg, db, batch_id: int, chain=None,
                 is_cancelled: Callable[[], bool] | None = None,
                 report: Callable[[int, str], None] | None = None,
                 *, task_id: int | None = None, manager=None,
                 temp_root: Path | None = None):
        self.cfg = cfg
        self.db = db
        self.batch_id = batch_id
        self.chain = chain
        self.task_id = task_id
        self.manager = manager
        self.temp_root = Path(temp_root) if temp_root is not None else None
        self._is_cancelled = is_cancelled or (lambda: False)
        self._report = report
        self._slots: dict[str, dict] = {}

    def slot(self, name: str) -> dict:
        """这条链路在本批次里的私有字典:整批共享的会话、下载器放这里。"""
        return self._slots.setdefault(name, {})

    def cancelled(self) -> bool:
        """批次被要求停止(服务关闭)后为 True。"""
        return bool(self._is_cancelled())

    def report(self, paper_id: int, status: str) -> None:
        """发布一篇的实时状态(进度列表里显示)。只是提示用:框架随后会用
        最终状态覆盖它。"""
        if self._report is None:
            return
        try:
            self._report(paper_id, status)
        except Exception:
            pass

    def option(self, name: str):
        """读这条链路声明过的一个开关的当前值(用户在页面「设置」里定的)。

        ``name`` 是 ``Switch`` 的短名(或完整配置键)。没声明过的开关读不到——
        抛 KeyError:凡是影响行为的取舍都得先声明,才会出现在「设置」窗口里。"""
        from ..settings import value as _value
        sw = self.chain.switch(name) if self.chain is not None else None
        if sw is None:
            raise KeyError(f"链路 {getattr(self.chain, 'NAME', self.chain)!r} "
                           f"没有声明开关 {name!r}:请在 SWITCHES 里加上它")
        return _value(self.cfg, sw)


class AcquireChain:
    """获取链路契约。类属性是元数据(界面上显示的就是它们),方法是需要实现的钩子。"""

    #: 稳定 id:出现在 API、配置和页面记忆里。小写字母/数字/下划线,必须唯一。
    NAME: str = ""
    #: 界面上的名字
    LABEL: str = ""
    #: 一句话说明(下拉项与弹窗里显示)
    SUMMARY: str = ""
    #: 需要浏览器吗——只用于界面提示
    NEEDS_BROWSER: bool = False
    #: 需要人在任务面板里做决定吗——True 时前端用 CDP 任务面板而不是进度条
    HUMAN_IN_LOOP: bool = False
    #: 执行方式:FRAMEWORK(默认)或 CHAIN
    EXECUTION: str = FRAMEWORK
    #: 内置链路之间的排列顺序(小的在前);外部链路按文件名排在内置链路之后
    ORDER: int = 100
    #: 这条链路的行为开关(见模块 docstring 的「开关」一节)。声明过的会出现在页面
    #: 的「设置」窗口里;framework 型链路用 ``ctx.option(短名)`` 读当前值
    SWITCHES: tuple[Switch, ...] = ()

    def switch(self, name: str) -> Switch | None:
        """按短名(或完整配置键)取这条链路声明的一个开关;没有就 None。"""
        for sw in self.SWITCHES or ():
            if sw.short == name or sw.key == name:
                return sw
        return None

    def configured(self, cfg) -> tuple[bool, str]:
        """(ready, 说明)。

        ready=False 时框架拒绝启动这条链路并返回 501;说明会原样显示给用户,
        所以要写清楚缺什么、怎么补。ready=True 时第二个元素是可选的提示
        (例如「Unpaywall 未配置,该步跳过」),没有就给空串。"""
        return True, ""

    def open_batch(self, ctx: ChainContext) -> None:
        """整批开始前调用一次(建会话、起下载器)。这里抛 NotConfigured 会让
        整批如实变成 not_configured,而不是假装成功。"""

    def close_batch(self, ctx: ChainContext) -> None:
        """整批结束后调用一次(不论成败,在 finally 里)。open_batch 里拿到的
        资源必须在这里释放。"""

    def fetch(self, paper: dict, workdir: Path, ctx: ChainContext) -> dict:
        """把 paper 这一篇的 PDF 弄到 workdir 里(FRAMEWORK 型必须实现)。

        paper 是 papers 表的一行(dict,至少有 id / doi / title)。
        返回 ``{"status": "downloaded", "pdf_path": "<workdir 里的文件>", "via": "<来源>"}``
        或 ``{"status": "<本文件顶部列出的失败状态>", "reason": "<给用户看的原因>"}``。
        """
        raise NotImplementedError(f"acquire chain {self.NAME!r} does not implement fetch()")

    def run_batch(self, paper_ids: list[int]) -> dict:
        """链路自己跑一个批次(CHAIN 型必须实现):立即返回批次的 batch_id 与
        progress 地址,实际工作在后台线程里进行。"""
        raise NotImplementedError(f"acquire chain {self.NAME!r} does not implement run_batch()")

    def describe(self) -> dict[str, Any]:
        """给 API 的元数据(configured 由调用方按当前配置另行求值)。"""
        return {
            "name": self.NAME,
            "label": self.LABEL or self.NAME,
            "summary": self.SUMMARY,
            "needs_browser": bool(self.NEEDS_BROWSER),
            "human_in_loop": bool(self.HUMAN_IN_LOOP),
            "execution": self.EXECUTION,
            "switches": [sw.key for sw in self.SWITCHES or ()],
        }
