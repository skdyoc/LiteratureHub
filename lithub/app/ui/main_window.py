"""主窗口:顶栏、获取链路栏、批量操作栏、左栏 / 列表 / 详情三栏,底部是 CDP 任务面板。
与页面的 index.html 同一个布局、同一批控件;行为逐个对应 web/app.js 的事件处理。

关窗口 = 退出(用户 2026-12-07 决定):这次运行期间有任务在跑先问一句;确认后向**自己的**服务发
``POST /api/shutdown``(复用原有语义:取消批次、只杀专用 Chrome、释放库锁)。附着在别人起的服务上时
只关窗口,不动那个服务。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from .. import paths
from ..api import ApiError, Client, friendly_error
from ..logic import chains as chain_logic
from ..logic import filters, texts
from . import settings_window, store as store_mod, theme
from . import widgets as w
from .acquire import AcquireController
from .cdp_panel import CdpPanel
from .detail import DetailPane
from .dialogs import dups as dups_mod
from .dialogs import elsevier as elsevier_mod
from .dialogs import imports as imports_mod
from .dialogs import kb as kb_mod
from .dialogs import review as review_mod
from .flow import FlowLayout
from .paper_table import PaperTable, PaperTableModel
from .pdf_view import PdfReader
from .progress import ProgressDialog
from .sidebar import Sidebar
from .workers import ShuttingDown, Tasks, close_bridge, in_gui, reopen_bridge, ui_call, ui_post
from .widgets import confirm, prompt, toast


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, base_url: str, owns_service: bool = False, transport=None, store=None,
                 poll_interval: float = 2.0, parent=None) -> None:
        super().__init__(parent)
        self.api = Client(base_url, transport=transport)
        self.base_url = base_url.rstrip("/")
        self.owns_service = owns_service
        self.poll_interval = poll_interval
        self.store = store if store is not None else store_mod.file_store(_data_root())
        self.tasks = Tasks()
        reopen_bridge()                  # this window's workers reach the GUI thread through it
        self.closing = False
        self.exit_code = 0
        self.ui_build = ""
        self._groups: list[dict] = []
        self._dialogs: dict[str, Any] = {}
        self._pdf_readers: dict[int, PdfReader] = {}
        self._settings_win: settings_window.SettingsWindow | None = None
        self._settings_on_applied: Callable | None = None   # the one-shot listener, if any
        self._stopping = False
        self._split_done = False
        #: set once this window has asked ITS service to stop (lithub.desktop waits for that to finish)
        self.shutdown_sent = False
        # ---- the page's `state`
        self.filter = filters.Filter()
        self.query = ""
        self.sort = "updated_desc"
        self.selected_id: int | None = None
        self.checked: set[int] = set()          # phase-5: multi-select paper ids
        self._rows: list[dict] = []             # current view's rows (quick-select by status)
        self._last_checked_id: int | None = None  # anchor row for shift-range tick selection
        self.chains: list[dict] = []            # 获取链路:下拉框里的选项与当前选择
        self.chain: str | None = None
        self.chain_default = "multisource"
        self.chain_fallback_default = True
        self._chain_err_key = ""
        self._build()
        self.setWindowTitle("LiteratureHub")
        screen = QtGui.QGuiApplication.primaryScreen()
        if screen is not None:                       # generous, but never bigger than the desktop
            avail = screen.availableGeometry()
            self.resize(min(1440, avail.width() - 60), min(880, avail.height() - 80))
        else:
            self.resize(1440, 880)

    # ================================================================ building
    #: sidebar / list / detail: the first layout, in these proportions at any window width
    _PANES = (200, 640, 460)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._split_done:             # only now does the splitter have a width to share out
            self._split_done = True
            width, total = self.split.width(), sum(self._PANES)
            self.split.setSizes([width * w // total for w in self._PANES])

    def _build(self) -> None:
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        self.root = QtWidgets.QVBoxLayout(central)
        self.root.setContentsMargins(0, 0, 0, 0)
        self.root.setSpacing(0)
        self.banner = theme.label("", "banner", wrap=True)
        self.banner.setVisible(False)
        self.root.addWidget(self.banner)

        # ---- top bar: two rows (search + status, then the actions) - the page's flex-wrap, made explicit
        top = QtWidgets.QVBoxLayout()
        top.setContentsMargins(10, 8, 10, 2)
        top.setSpacing(6)
        first = QtWidgets.QHBoxLayout()
        first.setSpacing(10)
        brand = theme.label("LiteratureHub")
        font = QtGui.QFont(brand.font())
        font.setPointSize(14)
        font.setBold(True)
        brand.setFont(font)
        first.addWidget(brand)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("全文搜索:标题/作者/摘要/正文;含中文时自动切换为子串检索(如:激波、学位论文)")
        self.search.setMinimumWidth(260)
        self.search.returnPressed.connect(self.do_search)
        first.addWidget(self.search, 1)
        first.addWidget(theme.button("搜索", slot=self.do_search))
        first.addWidget(theme.button("✕", tip="清空搜索", slot=self.clear_search))
        first.addSpacing(16)
        self.stat_chip = theme.label("…", "chip", tip="加载中")
        first.addWidget(self.stat_chip)
        # 「停止服务」用文字而不是电源符号 ⏻:那个字形 Windows 自带的字体里没有,只会显示成方框
        self.b_shutdown = theme.button(
            "停止服务", "danger", "停止后台服务:取消进行中的下载、关闭专用 Chrome、退出服务并释放数据库锁。"
            "关窗口之前点这里,就不会留下后台进程", slot=self.shutdown_service)
        first.addWidget(self.b_shutdown)
        top.addLayout(first)
        second = QtWidgets.QHBoxLayout()
        second.setSpacing(6)
        for text, tip, slot in (
                ("导入目录…", "非破坏性扫描,不会移动或修改任何文件", lambda: imports_mod.import_folder(self)),
                ("导入PDF", "上传一个或多个 PDF 直接入库(存入受管附件库)", lambda: imports_mod.import_pdf(self)),
                ("在线搜索(Elsevier)", "Scopus 在线搜索,勾选结果入库(需配置 API Key)", self.open_elsevier),
                ("审核队列", "低置信度元数据人工确认(确认/修改/拒绝,manual 留痕)", self.open_review),
                ("重复处理", "重复文献处理:疑似同文合并(保留一篇)、同哈希文件标记副本", self.open_dups),
                ("知识库问答", "基于全库 Markdown 的知识库问答(FTS 检索+AI;未配置密钥时如实报错)", self.open_kb),
                ("⚙ 设置", "设置:项目里所有的开关都在这里——界面、下载来源、Sci-Hub、代理与 VPN、浏览器下载、"
                           "AI、在线服务、导入。启用还是禁用由你决定;「应用」写入后立即生效,不用重启",
                 lambda: self.open_settings())):
            second.addWidget(theme.button(text, tip=tip, slot=slot))
        second.addStretch(1)
        top.addLayout(second)
        self.root.addLayout(top)

        # ---- 获取链路栏
        bar_tip = ("取 PDF 的方式叫「获取链路」,可以有多条。这里选中的先走;勾选「失败后换下一条」后,"
                   "没拿到的文献自动交给其余链路。往 extensions/acquire/ 新放的链路文件点 ↻ 即可出现,不用重启服务。")
        self.chainbar = QtWidgets.QFrame()
        self.chainbar.setObjectName("bar")
        self.chainbar.setToolTip(bar_tip)
        crow = QtWidgets.QHBoxLayout(self.chainbar)
        crow.setContentsMargins(10, 5, 10, 5)
        crow.setSpacing(8)
        crow.addWidget(theme.label("获取链路"))
        self.chain_select = QtWidgets.QComboBox()
        self.chain_select.setMinimumWidth(220)
        self.chain_select.currentIndexChanged.connect(lambda *_: self._chain_picked())
        crow.addWidget(self.chain_select)
        crow.addWidget(theme.tool_button("↻", "重新扫描获取链路:往 extensions/acquire/ 新放了(或改了)链路文件时点这里,"
                                             "不用重启服务", slot=lambda: self.refresh_chains()))
        crow.addWidget(theme.button("⚙ 下载选项", tip="打开「设置」窗口的下载分组:用哪些来源、Sci-Hub 的重试与超时、"
                                       "代理与 VPN、镜像列表——都由你决定", slot=lambda: self.open_settings("多源下载")))
        self.chain_fallback = QtWidgets.QCheckBox("失败后换下一条")
        self.chain_fallback.setToolTip("第一条链路没拿到的文献,自动交给其余链路(按下拉框里的顺序)")
        self.chain_fallback.toggled.connect(self._fallback_toggled)
        crow.addWidget(self.chain_fallback)
        self.chain_ask = QtWidgets.QCheckBox("每次发起前先问我")
        self.chain_ask.setToolTip("勾选后,每次点「批量获取全文 / 获取PDF」都先弹窗让你选,而不是直接用左边的下拉框")
        self.chain_ask.toggled.connect(self._ask_toggled)
        crow.addWidget(self.chain_ask)
        # the page's chain note wraps inside the bar (flex-wrap): the WHOLE note stays readable - it is
        # where "检测不到代理时会自动启动 …" is said. (It used to be elided to one line: on a 1440-wide
        # window exactly that part was cut off, visible only on hover.)
        self.chain_note = theme.label("", "note", wrap=True)
        crow.addWidget(self.chain_note, 1)
        self.chainbar.setVisible(False)
        self.root.addWidget(self.chainbar)

        # ---- 批量操作栏(有勾选才出现)
        self.bulkbar = QtWidgets.QFrame()
        self.bulkbar.setObjectName("bar")
        brow = QtWidgets.QHBoxLayout(self.bulkbar)
        brow.setContentsMargins(10, 5, 10, 5)
        brow.setSpacing(8)
        self.bulk_count = theme.label("已选 0", "chip")
        brow.addWidget(self.bulk_count)
        brow.addWidget(theme.button("批量转MD", tip="对所选中无 MD 的文献逐篇调用 MinerU(并发 1,进度提示)",
                                    slot=lambda: self.acquire.start_bulk_convert(self.checked)))
        brow.addWidget(theme.button("批量获取全文", tip="批量获取全文:按「获取链路」下拉框的选择来取"
                                       "(默认多源下载优先,失败再转 CDP 浏览器);带进度条",
                                    slot=lambda: self.acquire.start(self.checked)))
        brow.addWidget(theme.button("CDP批量下载", tip="CDP 批量下载:仅限文献类(article/thesis/conference)且无 PDF;"
                                       "首次进入每个出版商域名会暂停等你完成人机验证",
                                    slot=lambda: self.acquire.start_cdp(self.checked)))
        brow.addWidget(theme.button("批量移除", tip="移除所选文献记录(可选同时删受管附件,原文件永不触碰)",
                                    slot=self.bulk_remove))
        brow.addWidget(theme.label("分组:"))
        self.bk_group = QtWidgets.QComboBox()
        self.bk_group.setMinimumWidth(140)
        brow.addWidget(self.bk_group)
        brow.addWidget(theme.button("加入", slot=lambda: self.bulk_group("add")))
        brow.addWidget(theme.button("移出", slot=lambda: self.bulk_group("remove")))
        brow.addWidget(theme.button("取消选择", slot=self.clear_checked))
        brow.addStretch(1)
        self.bulkbar.setVisible(False)
        self.root.addWidget(self.bulkbar)

        # ---- three panes
        self.split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.sidebar = Sidebar()
        self.sidebar.navigated.connect(self._navigated)
        self.sidebar.group_toggled.connect(self._group_toggled)
        self.sidebar.new_group.connect(self.new_group)
        self.sidebar.new_smart_group.connect(self.new_smart_group)
        self.sidebar.rename_group.connect(self.rename_group)
        self.sidebar.delete_group.connect(self.delete_group)
        self.split.addWidget(self.sidebar)

        listp = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(listp)
        lv.setContentsMargins(0, 8, 0, 0)
        lv.setSpacing(6)
        head = QtWidgets.QHBoxLayout()
        self.sort_box = QtWidgets.QComboBox()
        for value, text in texts.SORT_OPTIONS:
            self.sort_box.addItem(text, value)
        self.sort_box.setCurrentIndex(0)
        self.sort_box.currentIndexChanged.connect(lambda *_: self._sort_picked())
        head.addWidget(self.sort_box)
        self.list_title = theme.label("全部文献")
        self.list_title.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(self.list_title)
        head.addStretch(1)
        head.addWidget(theme.label("快捷选:", "hint", tip="把当前分组(列表)中符合状态的文献加入已选,可配合上方的批量操作"))
        for field, want, text in texts.QUICK_SELECTS:
            head.addWidget(theme.button(text, tip=f"把当前列表里 {text} 的文献加入已选",
                                        slot=lambda _f=field, _w=want: self.quick_select(_f, _w)))
        lv.addLayout(head)
        self.model = PaperTableModel()
        self.table = PaperTable(self.model)
        self.table.clicked_paper.connect(self._row_clicked)
        self.table.ticked.connect(self._ticked)
        self.table.header.toggled.connect(self.select_all)
        lv.addWidget(self.table, 1)
        self.empty = theme.label("没有符合条件的文献", "hint")
        self.empty.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty.setVisible(False)
        self.empty.setMinimumHeight(48)
        lv.addWidget(self.empty)
        self.split.addWidget(listp)

        self.detail = DetailPane(self)
        self.split.addWidget(self.detail)
        # the list is the working area: it takes whatever the window has to spare. The three
        # widths themselves are applied when the window is first shown (showEvent) - a splitter
        # that has never been laid out has no width to share out yet
        self.split.setStretchFactor(0, 0)
        self.split.setStretchFactor(1, 1)
        self.split.setStretchFactor(2, 0)
        self.root.addWidget(self.split, 1)

        # ---- everything that is not on the page itself
        self.progress = ProgressDialog(self)
        self.acquire = AcquireController(self)
        self.cdp_panel = CdpPanel(self)
        self.conn = theme.label("", "hint")
        self.statusBar().addPermanentWidget(self.conn)
        self.set_online(True)

    # ================================================================ threads
    def run(self, name: str, fn: Callable, *args, done: Callable | None = None,
            fail: Callable | None = None) -> None:
        """Start a unit of background work (one name = one line in the close prompt)."""
        def job():
            out = fn(*args)
            self._note_online(True)
            return out

        def bad(e: Exception) -> None:
            if isinstance(e, ApiError) and e.status is None:
                self._note_online(False)
            if fail is not None:
                fail(e)
            else:
                self.toast(friendly_error(e, name) if isinstance(e, ApiError)
                           else f"{name}失败({type(e).__name__}): {e}", True)
        self.tasks.start(name, job, done=done, fail=bad)

    def _note_online(self, ok: bool) -> None:
        if in_gui():
            self.set_online(ok)
        else:
            try:
                ui_post(self.set_online, ok)
            except ShuttingDown:
                pass

    def set_online(self, ok: bool) -> None:
        if self._stopping:
            return
        self.conn.setText(f"● 已连接 {self.base_url}" if ok else f"○ 服务不可达 {self.base_url}")
        self.conn.setStyleSheet(f"color:{theme.OK};" if ok else f"color:{theme.BAD};")

    def toast(self, msg: str, is_err: bool = False) -> None:
        if not self.closing:
            toast(self, msg, is_err)

    def _confirm(self, text: str) -> bool:
        return confirm(self, text)

    # ================================================================ boot & refresh
    def boot(self) -> None:
        self.run("读取版本", lambda: self.api.version(), done=lambda v: setattr(self, "ui_build", v),
                 fail=lambda _e: None)
        self.refresh_stats()
        self.refresh_papers()
        self.refresh_jobs()
        self.refresh_groups()
        self.load_chains()            # 获取链路下拉框(失败不影响其余功能,按钮退回原行为)

    def refresh_after_acquire(self, ids) -> None:
        self.refresh_stats()
        self.refresh_papers()
        self.refresh_groups()
        self.refresh_jobs()
        if self.selected_id is not None and self.selected_id in ids:
            self.select_paper(self.selected_id)

    def refresh_after_cdp(self) -> None:
        self.refresh_stats()
        self.refresh_papers()
        self.refresh_groups()

    def refresh_stats(self) -> None:
        self.run("读取统计", lambda: self.api.get(paths.STATS), done=self._show_stats)

    def _show_stats(self, s: dict) -> None:
        self.stat_chip.setText(f"{s.get('papers', 0)} 篇 / {s.get('with_pdf', 0)} PDF / "
                               f"{s.get('with_md', 0)} MD / {s.get('files', 0)} 文件")
        self.stat_chip.setToolTip(self.stat_chip.text())
        self.sidebar.set_stats(s)

    def refresh_papers(self) -> None:
        self.load_papers()

    def refresh_jobs(self) -> None:
        self.run("读取任务", lambda: self.api.get(paths.JOBS, limit=8), done=self.sidebar.set_jobs)

    def refresh_groups(self) -> None:
        self.run("读取分组", lambda: self.api.get(paths.GROUPS), done=self._show_groups)

    def _show_groups(self, gs: list) -> None:
        self._groups = list(gs)
        self.sidebar.set_groups(self._groups, self.filter.group_id)
        cur = self.bk_group.currentData()       # the bulkbar dropdown stays in sync
        self.bk_group.blockSignals(True)
        self.bk_group.clear()
        self.bk_group.addItem("— 选择分组 —", None)
        for g in gs:
            if g.get("kind") == "manual":
                self.bk_group.addItem(g["name"], g["id"])
        idx = self.bk_group.findData(cur) if cur is not None else -1
        self.bk_group.setCurrentIndex(idx if idx >= 0 else 0)
        self.bk_group.blockSignals(False)

    # ================================================================ the list
    def load_papers(self) -> None:
        params = filters.list_params(self.query, self.filter, self.sort)
        self.run("读取列表", lambda: self.api.get(paths.PAPERS, **params), done=self._show_rows)

    def _show_rows(self, rows: list) -> None:
        self._rows = list(rows)
        self._last_checked_id = None
        self.model.set_rows(self._rows)
        self.model.set_selected(self.selected_id)
        self.table.header.set_checked(bool(rows) and all(r["id"] in self.checked for r in rows))
        self.empty.setVisible(not rows)

    def select_paper(self, pid: int | None) -> None:
        self.selected_id = pid
        self.model.set_selected(pid)
        if pid is None:
            self.detail.show_empty()
            return

        def late(d: dict, _pid=pid) -> None:    # a slow answer for a paper already left
            if _pid == self.selected_id:
                self.detail.show_paper(d)
        self.run("读取文献", lambda: self.api.get(paths.PAPER.format(pid)), done=late)

    def _row_clicked(self, pid: int) -> None:
        self.select_paper(pid)

    def do_search(self) -> None:
        self.query = self.search.text().strip()
        self.load_papers()

    def clear_search(self) -> None:
        self.search.setText("")
        self.query = ""
        self.load_papers()

    def _sort_picked(self) -> None:
        self.sort = self.sort_box.currentData() or "updated_desc"
        self.load_papers()

    def _navigated(self, flt: filters.Filter) -> None:
        self.filter = flt
        self.list_title.setText(flt.title)
        self.sidebar.mark_active(flt)
        self.sidebar.mark_group(flt.group_id)
        self.load_papers()

    # ---- ticking ------------------------------------------------------------
    def _ticked(self, pid: int, shift: bool) -> None:
        if shift and self._last_checked_id is not None:
            # SHIFT-RANGE: tick every row between the anchor and here
            ids = [r["id"] for r in self._rows]
            if pid in ids and self._last_checked_id in ids:
                a, b = ids.index(self._last_checked_id), ids.index(pid)
                self.checked.update(ids[min(a, b):max(a, b) + 1])
        elif pid in self.checked:
            self.checked.discard(pid)
        else:
            self.checked.add(pid)
        self._last_checked_id = pid
        self.refresh_bulkbar()

    def select_all(self, checked: bool) -> None:
        for r in self._rows:
            if checked:
                self.checked.add(r["id"])
            else:
                self.checked.discard(r["id"])
        self.refresh_bulkbar()

    def quick_select(self, field: str, want: str) -> None:
        """Tick papers by pdf/md status within the CURRENT view so bulk buttons operate
        on exactly the papers the user sees."""
        n = 0
        for r in self._rows:
            if texts.quick_hit(r, field, want):
                self.checked.add(r["id"])
                n += 1
        self.refresh_bulkbar()
        label = next(t for f, w_, t in texts.QUICK_SELECTS if f == field and w_ == want)
        self.toast(f"已选中当前列表中 {n} 篇({label})")

    def clear_checked(self) -> None:
        self.checked.clear()
        self.refresh_bulkbar()

    def refresh_bulkbar(self) -> None:
        n = len(self.checked)
        self.bulkbar.setVisible(n > 0)
        self.bulk_count.setText(f"已选 {n}")
        self.model.set_checked(self.checked)
        self.table.header.set_checked(bool(self._rows) and all(r["id"] in self.checked for r in self._rows))

    # ---- bulk operations ------------------------------------------------------
    def bulk_remove(self) -> None:
        ids = list(self.checked)
        del_files = self._confirm(
            f"移除 {len(ids)} 篇文献的数据库记录?\n\n"
            "【同时删除受管附件?】确定=删除 data/library 内副本(原文件永不触碰);取消=仅移除记录")
        if not self._confirm(f"最终确认:移除 {len(ids)} 篇{'(含受管附件)' if del_files else '(仅记录)'}。继续?"):
            return

        def job() -> dict:
            return self.api.post(paths.PAPERS_DELETE_BATCH,
                                 {"paper_ids": ids, "delete_managed": del_files})

        def done(r: dict) -> None:
            ok_n = sum(1 for x in (r.get("results") or []) if not x.get("error"))
            self.toast(f"已移除 {ok_n}/{len(ids)}(受管附件删除={str(del_files).lower()};原文件未动)")
            self.checked.clear()
            self.refresh_bulkbar()
            self.refresh_stats()
            self.refresh_papers()
            self.refresh_groups()
        self.run("批量移除", job, done=done)

    def bulk_group(self, action: str) -> None:
        gid = self.bk_group.currentData()
        if not gid:
            self.toast("请先在下拉框选择一个分组")
            return
        ids = list(self.checked)

        def job() -> dict:
            return self.api.post(paths.GROUP_PAPERS.format(gid), {"paper_ids": ids, "action": action})

        def done(r: dict) -> None:
            self.toast(f"{'加入' if action == 'add' else '移出'}分组完成({r.get('changed')} 条变更)")
            self.refresh_groups()
        self.run("分组", job, done=done)

    # ---- groups panel ----------------------------------------------------------
    def new_group(self) -> None:
        name = prompt(self, "新建手动分组名称:")
        if not name:
            return

        def job() -> dict:
            return self.api.post(paths.GROUPS, {"name": name, "kind": "manual"})

        def done(_r: dict) -> None:
            self.toast(f"分组已创建:{name}(勾选文献后用操作条加入)")
            self.refresh_groups()
        self.run("新建分组", job, done=done)

    def new_smart_group(self) -> None:
        by = prompt(self, "智能分组规则类型:\nyear(按年份) / journal(按期刊名) / tag(按标签) / "
                          "has_pdf(true|false) / has_md(true|false)", "year")
        if not by:
            return
        if by in ("year", "journal", "tag"):
            value = prompt(self, f"规则值({'如 2023' if by == 'year' else '如 open access' if by == 'tag' else '期刊全名'}):")
            if not value:
                return
            if by == "year":
                try:
                    value = int(value)
                except ValueError:
                    pass
        else:
            value = prompt(self, "值(true/false):", "true") != "false"
        name = prompt(self, "智能分组名称:", f"{by}={value}")
        if not name:
            return

        def job() -> dict:
            return self.api.post(paths.GROUPS, {"name": name, "kind": "smart", "criteria": {"by": by, "value": value}})

        def done(_r: dict) -> None:
            self.toast(f"智能分组已创建:{name}")
            self.refresh_groups()
        self.run("新建智能分组", job, done=done)

    def rename_group(self, g: dict) -> None:
        name = prompt(self, "分组重命名:", g["name"])
        if not name or name == g["name"]:
            return
        self.run("分组重命名", lambda: self.api.patch(paths.GROUP.format(g["id"]), {"name": name}),
                 done=lambda _r: self.refresh_groups())

    def delete_group(self, g: dict) -> None:
        if not self._confirm(f"删除分组「{g['name']}」?(仅解绑,文献不受影响)"):
            return

        def done(_r: dict) -> None:
            if self.filter.group_id == g["id"]:
                self._navigated(filters.Filter())
            self.refresh_groups()
        self.run("删除分组", lambda: self.api.delete(paths.GROUP.format(g["id"])), done=done)

    def _group_toggled(self, g: dict) -> None:
        if self.filter.group_id == g["id"]:         # click again = clear filter
            self._navigated(filters.Filter())
        else:
            self._navigated(filters.for_group(g["id"], g["name"]))

    # ================================================================ 获取链路
    def load_chains(self, keep: bool = False, then: Callable[[], None] | None = None) -> None:
        """(GUI side) Re-read the chain list; `then` runs on the GUI thread afterwards."""
        self.run("读取链路", lambda: self.api.get(paths.ACQUIRE_CHAINS),
                 done=lambda data: (self._adopt_chains(data), then() if then else None),
                 fail=lambda _e: self._chains_failed(keep))

    def load_chains_now(self) -> None:
        """(worker side) The same, blocking: an orchestration must see the fresh list before it goes on."""
        ui_call(self._adopt_chains, self.api.get(paths.ACQUIRE_CHAINS))

    def _adopt_chains(self, r: dict) -> None:
        self.chains = list(r.get("chains") or [])
        self.chain_default = r.get("default_chain") or "multisource"
        self.chain_fallback_default = bool(r.get("fallback"))
        errs = r.get("errors") or []
        key = chain_logic.error_key(errs)
        if errs and key != self._chain_err_key:
            self.toast("有获取链路没加载成功(其余链路不受影响): " + chain_logic.error_text(errs), True)
        self._chain_err_key = key
        self.render_chain_bar()

    def _chains_failed(self, keep: bool) -> None:
        if not keep:                # keep=true: 请求失败时保留上次的链路列表(发起前的静默重扫用)
            self.chains = []
        self.render_chain_bar()

    def refresh_chains(self) -> None:
        """热插拔目录里新放/改了链路文件:点这里重新扫描,不用重启服务"""
        before = len(self.chains)

        def after() -> None:
            if len(self.chains) != before:
                self.toast(f"已重新扫描获取链路:现在 {len(self.chains)} 条(之前 {before} 条)")
        self.load_chains(keep=True, then=after)

    def render_chain_bar(self) -> None:
        # 没有链路可选(后端没有这个接口或服务异常)时整栏收起,不留一个空下拉框
        self.chainbar.setVisible(bool(self.chains))
        saved = self.store.get(chain_logic.CHAIN_STORE["chain"])
        # 记住的链路被删了(热插拔文件拿走)就退回默认值,不让下拉框停在空选项上
        self.chain = chain_logic.current_chain(self.chains, saved, self.chain_default)
        self.chain_select.blockSignals(True)
        self.chain_select.clear()
        for c in self.chains:
            self.chain_select.addItem(chain_logic.chain_option_text(c), c["name"])
        self.chain_select.setCurrentIndex(max(0, self.chain_select.findData(self.chain)))
        self.chain_select.blockSignals(False)
        self.chain_select.setToolTip(chain_logic.chain_bar_tip(self.chains))
        self.chain_fallback.blockSignals(True)
        self.chain_fallback.setChecked(self.store.get(chain_logic.CHAIN_STORE["fallback"],
                                                      "1" if self.chain_fallback_default else "0") == "1")
        self.chain_fallback.blockSignals(False)
        self.chain_ask.blockSignals(True)
        self.chain_ask.setChecked(self.store.get(chain_logic.CHAIN_STORE["ask"], "0") == "1")
        self.chain_ask.blockSignals(False)
        cur = next((c for c in self.chains if c["name"] == self.chain), None)
        self.chain_note.setText(chain_logic.chain_note(cur))
        self.sync_download_tip()

    def sync_download_tip(self) -> None:
        """文献页的「获取PDF」走的就是这里选中的链路,悬停时说清楚是哪一条"""
        button = getattr(self.detail, "b_download", None)
        if button is not None:
            cur = next((c for c in self.chains if c["name"] == self.chain), None)
            button.setToolTip(chain_logic.download_button_tip(cur, self.chain_fallback.isChecked()))

    def _chain_picked(self) -> None:
        name = self.chain_select.currentData()
        if name is None or name == self.chain:
            return
        self.store.set(chain_logic.CHAIN_STORE["chain"], name)
        self.render_chain_bar()

    def _fallback_toggled(self, on: bool) -> None:
        self.store.set(chain_logic.CHAIN_STORE["fallback"], "1" if on else "0")
        self.sync_download_tip()

    def _ask_toggled(self, on: bool) -> None:
        self.store.set(chain_logic.CHAIN_STORE["ask"], "1" if on else "0")

    def chain_fallback_checked(self) -> bool:
        return self.chain_fallback.isChecked()

    def chain_ask_checked(self) -> bool:
        return self.chain_ask.isChecked()

    def remember_chain_pick(self, pick: dict) -> None:
        self.store.set(chain_logic.CHAIN_STORE["chain"], pick["chain"])
        self.store.set(chain_logic.CHAIN_STORE["fallback"], "1" if pick.get("fallback") else "0")
        self.render_chain_bar()

    # ================================================================ settings
    def open_settings(self, group: str | None = None, parent=None, on_applied: Callable | None = None) -> None:
        """One settings window at a time, re-used every time (the page re-reads and re-renders
        its one modal). `parent` makes it open above e.g. the 发起前询问 dialog: while that
        dialog runs modally, only its own children take input."""
        win = self._settings_win
        if win is None:
            win = self._settings_win = settings_window.SettingsWindow(self, parent=parent)
            win.applied.connect(self.settings_applied)
        elif win.parentWidget() is not (parent or self):
            win.hide()
            win.setParent(parent or self)             # setParent() hides it and drops the Dialog flag
            win.setWindowFlags(QtCore.Qt.WindowType.Dialog)
        if self._settings_on_applied is not None:     # one listener for the latest opening
            try:
                win.applied.disconnect(self._settings_on_applied)
            except (RuntimeError, TypeError):
                pass
        self._settings_on_applied = on_applied
        if on_applied is not None:
            win.applied.connect(on_applied)
        win.pop_up(group)

    def settings_applied(self, _keys=None) -> None:
        self.load_chains(keep=True)      # 链路栏的提示(如「Sci-Hub 已关闭」)跟着更新

    # ================================================================ dialogs
    def _dialog(self, key: str, make: Callable):
        if key not in self._dialogs:
            self._dialogs[key] = make()
        return self._dialogs[key]

    def open_elsevier(self) -> None:
        self._dialog("elsevier", lambda: elsevier_mod.ElsevierDialog(self)).pop_up()

    def open_review(self) -> None:
        self._dialog("review", lambda: review_mod.ReviewDialog(self)).pop_up()

    def open_dups(self) -> None:
        self._dialog("dups", lambda: dups_mod.DupsDialog(self)).pop_up()

    def open_kb(self) -> None:
        self._dialog("kb", lambda: kb_mod.KbDialog(self)).pop_up()

    # ================================================================ PDF
    def open_pdf(self, pid: int, _status=None) -> None:
        """「打开PDF」:用哪个看是用户的开关(app.pdf_reader);内置阅读器不行时退回系统默认程序。"""
        def job():
            how = self.api.setting("app.pdf_reader") or "builtin"
            if how != "builtin":
                return how, None, ""
            try:
                import pymupdf
                data = self.api.get_bytes(paths.PAPER_PDF.format(pid))
                with pymupdf.open(stream=data, filetype="pdf") as check:   # is it a readable PDF at all?
                    check.page_count
                return how, data, ""
            except ApiError:
                raise
            except Exception as e:                    # pymupdf missing, or not a readable PDF
                return how, None, f"{type(e).__name__}: {e}"

        def done(out) -> None:
            how, data, why = out
            if data is not None:
                self.show_pdf_reader(pid, data)
                return
            if how == "builtin":
                self.toast(f"内置阅读器不可用({why})——改用系统默认程序打开", True)
            self.open_external(paths.PAPER_PDF.format(pid))
        self.run("打开PDF", job, done=done)

    def show_pdf_reader(self, pid: int, data: bytes) -> None:
        old = self._pdf_readers.get(pid)
        if old is not None and old.isVisible():
            old.raise_()                   # already open: bring it forward
            old.activateWindow()
            return
        row = next((r for r in self._rows if r["id"] == pid), None)
        title = (row or {}).get("title") or texts.basename((row or {}).get("folder")) or f"文献 #{pid}"
        url = paths.PAPER_PDF.format(pid)
        reader = PdfReader(data, title, open_external=lambda: self.open_external(url), parent=self)
        self._pdf_readers[pid] = reader
        reader.show()

    def open_external(self, path: str) -> None:
        url = QtCore.QUrl(self.base_url + path)
        if not QtGui.QDesktopServices.openUrl(url):
            self.toast(f"无法交给系统程序打开,地址是:{url.toString()}", True)

    # ================================================================ stale / stop / close
    def show_stale_banner(self) -> None:
        if self.banner.isVisible():
            return
        self.banner.setText("后端代码已更新,当前 app 窗口是旧版(确认面板不会显示)。"
                            "请关闭并重新启动 app 后再跑批次。")
        self.banner.show()

    def shutdown_service(self) -> None:
        if not self._confirm("关闭后台服务?\n\n· 取消进行中的 CDP 批量下载\n· 关闭专用 Chrome 窗口\n"
                             "· 退出后端服务并释放数据库锁\n\n之后即可放心关闭本窗口。"):
            return

        def job() -> None:
            try:
                self.api.post(paths.SHUTDOWN, {})
            except ApiError:
                pass                    # the server exits mid-response; that IS the success path
        self.run("关闭后台服务", job, done=lambda _out: self._service_stopped())

    def _service_stopped(self) -> None:
        self.set_online(False)          # first: the lamp must say the service is gone (it stops updating afterwards)
        self._stopping = True
        self.show_stopped_page()

    def show_stopped_page(self) -> None:
        page = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(page)
        v.addStretch(1)
        for text, name in (("服务已停止", "title"),
                           ("后台进程与数据库锁已释放,现在可以关闭本窗口。", ""),
                           ("下次使用:双击 start.bat(或 LiteratureHub.exe)", "hint")):
            lbl = theme.label(text, name)
            lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            v.addWidget(lbl)
        v.addStretch(1)
        self.setCentralWidget(page)
        self.cdp_panel.chip.setVisible(False)

    def _server_running_jobs(self) -> list[str]:
        """Batches somebody started from the browser page attached to OUR service."""
        try:
            jobs = self.api.get(paths.JOBS, limit=50, timeout=2.0)
        except Exception:
            return []
        return [f"{j.get('kind')} #{j.get('id')}" for j in jobs if j.get("status") == "running"]

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._stopping:                # the service is already gone: just close
            event.accept()
            return
        names = sorted(set(self.tasks.running()))
        if self.owns_service:
            names = sorted(set(names) | set(self._server_running_jobs()))
        if names:
            what = ("关窗口会结束程序并停止后台服务。仍要退出?" if self.owns_service
                    else "关窗口后它们的结果不会再显示。仍要关闭?")
            if not self._confirm(f"有 {len(names)} 个任务还在进行:{', '.join(names)}\n\n{what}"):
                event.ignore()
                return
        self.closing = True
        close_bridge()                    # workers stop quietly from here on
        self._stopping = True
        self.cdp_panel.chip.setVisible(False)
        for dlg in self.findChildren(QtWidgets.QDialog):
            dlg.hide()                   # not close(): an open settings window would ask about drafts
        self.progress.hide()
        if self.owns_service:
            try:                          # cancel batches, kill dedicated Chrome, release the db lock
                # 4 s at most: nothing is on screen any more to wait for, and lithub.desktop's
                # backstop stops the server thread as well if this never got through
                self.api.post(paths.SHUTDOWN, {}, timeout=4.0)
                self.shutdown_sent = True
            except Exception:
                pass
        event.accept()
        QtWidgets.QApplication.instance().quit()

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        if self.cdp_panel.chip.isVisible():
            self.cdp_panel.place_chip()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if self.cdp_panel.chip.isVisible():
            self.cdp_panel.place_chip()


def _data_root():
    from ...config import default_root
    return default_root()
