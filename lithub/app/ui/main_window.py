"""主窗口:顶栏、获取链路栏、批量操作栏、左栏 / 列表 / 详情三栏,底部是 CDP 任务面板。

关窗口 = 退出(用户 2026-12-07 决定):这次运行期间有任务在跑先问一句;确认后向**自己的**服务发
``POST /api/shutdown``(复用原有语义:取消批次、只杀专用 Chrome、释放库锁)。附着在别人起的服务上时
只关窗口,不动那个服务。
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from ... import __version__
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
from .icons import icon
from .paper_table import PaperTable, PaperTableModel
from .pdf_view import PdfReader
from .progress import ProgressDialog
from .sidebar import Sidebar
from .workers import ShuttingDown, Tasks, close_bridge, in_gui, reopen_bridge, ui_call, ui_post
from .widgets import confirm, prompt, toast


class MainWindow(QtWidgets.QMainWindow):
    _ACTIVE_TASKS = "queued,running,awaiting_user"
    def __init__(self, base_url: str, owns_service: bool = False, transport=None, store=None,
                 poll_interval: float = 2.0, parent=None, token: str | None = None,
                 root=None) -> None:
        super().__init__(parent)
        self.api = Client(base_url, transport=transport, token=token)
        self.base_url = base_url.rstrip("/")
        self.owns_service = owns_service
        self.poll_interval = poll_interval
        self.data_root = root
        from ...core.libraries import profile
        self.store = store if store is not None else store_mod.file_store(
            profile(Path(root)) if root is not None else _data_root())
        self.tasks = Tasks()
        reopen_bridge()                  # this window's workers reach the GUI thread through it
        self.closing = False
        self.exit_code = 0
        self._groups: list[dict] = []
        self._dialogs: dict[str, Any] = {}
        self._pdf_readers: dict[int, PdfReader] = {}
        self._settings_win: settings_window.SettingsWindow | None = None
        self._settings_on_applied: Callable | None = None   # the one-shot listener, if any
        self._stopping = False
        self._tray = None
        self._jobs_loading = False
        self._split_done = False
        self._narrow = False
        self._wide_sidebar = True
        self._wide_detail = True
        #: set once this window has asked ITS service to stop (lithub.desktop waits for that to finish)
        self.shutdown_sent = False
        # ---- the page's `state`
        self.filter = filters.Filter()
        self.query = ""
        self.sort = "updated_desc"
        self.selected_id: int | None = None
        self.checked: set[int] = set()          # phase-5: multi-select paper ids
        self._rows: list[dict] = []             # current view's rows (quick-select by status)
        self._list_request = self._detail_request = 0
        self._last_checked_id: int | None = None  # anchor row for shift-range tick selection
        self.chains: list[dict] = []            # 获取链路:下拉框里的选项与当前选择
        self.chain: str | None = None
        self.chain_default = "multisource"
        self.chain_fallback_default = True
        self._chain_err_key = ""
        self._build()
        self._job_timer = QtCore.QTimer(self)
        self._job_timer.setInterval(5000)
        self._job_timer.timeout.connect(self.refresh_jobs)
        library = Path(root).name if root is not None else ""
        self.setWindowTitle(f"{library}  ·  LiteratureHub {__version__}" if library
                            else f"LiteratureHub {__version__}")
        screen = QtGui.QGuiApplication.primaryScreen()
        if screen is not None:                       # generous, but never bigger than the desktop
            avail = screen.availableGeometry()
            self.resize(min(1440, avail.width() - 60), min(880, avail.height() - 80))
        else:
            self.resize(1440, 880)

    # ================================================================ building
    #: sidebar / list / detail: the first layout, in these proportions at any window width
    _PANES = (226, 724, 414)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._fit_workspace()
        if not self._split_done:             # only now does the splitter have a width to share out
            self._split_done = True
            width, total = self.split.width(), sum(self._PANES)
            self.split.setSizes([width * w // total for w in self._PANES])

    def _pane_button(self, shape, caption, keys, layout):
        button = theme.button("", tip=f"显示或收起{caption}    {keys}")
        button.setObjectName("chrome")
        button.setAccessibleName(caption)
        button.setCheckable(True)
        button.setChecked(True)
        button.setShortcut(QtGui.QKeySequence(keys))
        button.setIcon(icon(shape))
        button.setIconSize(QtCore.QSize(19, 19))
        button.setFixedWidth(38)
        button.toggled.connect(lambda on: self._change_pane(shape, on))
        layout.addWidget(button)
        return button

    def _change_pane(self, shape, on):
        left = shape == "left"
        if self._narrow and on:
            (self.detail_button if left else self.sidebar_button).setChecked(False)
        if not self._narrow:
            if left:
                self._wide_sidebar = on
            else:
                self._wide_detail = on
        (self.sidebar if left else self.detail).setVisible(on)

    def _fit_workspace(self):
        narrow = self.width() < 1000
        self.brand.setVisible(not narrow)
        self.task_button.setMaximumWidth(120 if narrow else 220)
        self.search.setPlaceholderText("搜索文献  Ctrl+K" if narrow else "搜索题名、作者、DOI 或正文    Ctrl+K")
        if narrow != self._narrow:
            self._narrow = narrow
            self.sidebar_button.setChecked(not narrow and self._wide_sidebar)
            self.detail_button.setChecked(self._wide_detail)
        self.bulk_layout.setDirection(QtWidgets.QBoxLayout.TopToBottom
                                      if self.width() < 1080 else QtWidgets.QBoxLayout.LeftToRight)

    def show_shortcuts(self):
        w.text_dialog(self, "键盘快捷键",
                      "Ctrl+K         定位搜索框\nF5             刷新文献库\n"
                      "Ctrl+B         显示或收起导航栏\nCtrl+Shift+D   显示或收起详情栏\n"
                      "Ctrl+S         保存正在编辑的题录\n\n"
                      "文献列表\n↑ / ↓          浏览文献\n空格           勾选或取消当前行\n"
                      "Shift+空格     连续勾选一段\nCtrl+A         勾选当前列表\nEsc            取消勾选\n"
                      "双击标题       打开已有 PDF，或展开文献详情")

    def _activate_paper(self, index):
        if index.column() != PaperTableModel.COL_TITLE or not index.isValid():
            return
        row = self._rows[index.row()]
        if row.get("pdf_status") == "available":
            self.open_pdf(row["id"])
        else:
            self.detail_button.setChecked(True)

    def _copy_paper_field(self, text, label):
        QtWidgets.QApplication.clipboard().setText(text)
        self.toast(f"已复制{label}")

    def _paper_menu(self, position):
        index = self.table.indexAt(position)
        if not index.isValid():
            return
        row = self._rows[index.row()]
        pid = row["id"]
        menu = QtWidgets.QMenu(self.table)
        menu.setAttribute(QtCore.Qt.WA_DeleteOnClose)

        def show():
            self.detail_button.setChecked(True)
            self.select_paper(pid)

        menu.addAction("查看详情", show)
        if row.get("pdf_status") == "available":
            menu.addAction("打开 PDF", lambda: self.open_pdf(pid))
        else:
            menu.addAction("获取全文…", lambda: self.acquire.start([pid]))
        menu.addSeparator()
        for field, label in (("title", "标题"), ("doi", "DOI")):
            value = str(row.get(field) or "")
            action = menu.addAction(f"复制{label}",
                                    lambda _=False, v=value, name=label: self._copy_paper_field(v, name))
            action.setEnabled(bool(value))
        menu.addSeparator()
        menu.addAction("取消勾选此篇" if pid in self.checked else "勾选此篇",
                       lambda: self._ticked(pid, False))
        menu.popup(self.table.viewport().mapToGlobal(position))

    def _build(self) -> None:
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        central.setMinimumSize(760, 390)
        self.root = QtWidgets.QVBoxLayout(central)
        self.root.setContentsMargins(0, 0, 0, 0)
        self.root.setSpacing(0)

        # ---- search and actions
        top = QtWidgets.QFrame()
        top.setObjectName("toolbar")
        first = QtWidgets.QHBoxLayout(top)
        first.setContentsMargins(16, 12, 16, 12)
        first.setSpacing(8)
        brand_icon = theme.label("", "brand-icon")
        brand_icon.setPixmap(icon("library", "white").pixmap(23, 23))
        brand_icon.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        brand_icon.setFixedSize(34, 34)
        first.addWidget(brand_icon)
        brand = theme.label("LiteratureHub", "brand")
        brand.setMinimumWidth(142)
        first.addWidget(brand)
        self.brand = brand
        self.sidebar_button = self._pane_button("left", "导航栏", "Ctrl+B", first)
        self.search = QtWidgets.QLineEdit()
        self.search.setObjectName("global-search")
        self.search.setClearButtonEnabled(True)
        search_shortcut = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+K"), self)
        search_shortcut.activated.connect(self.search.setFocus)
        self.search.setToolTip("Ctrl+K 定位，回车搜索。清空搜索框恢复当前分组。")
        self.search.textEdited.connect(self._search_edited)
        self.search.addAction(icon("search"), QtWidgets.QLineEdit.LeadingPosition)
        self.search.setMinimumWidth(132)
        self.search.setMaximumWidth(580)
        self.search.returnPressed.connect(self.do_search)
        first.addWidget(self.search, 4)
        search_button = theme.button("搜索", slot=self.do_search)
        search_button.setFixedWidth(64)
        first.addWidget(search_button)
        first.addStretch(1)
        self.stat_chip = theme.label("…", "chip", tip="加载中")
        self.stat_chip.setParent(self)
        self.stat_chip.hide()
        self.task_button = theme.button("任务中心", slot=self.open_task_center)
        self.task_button.setIcon(icon("tasks"))
        first.addWidget(self.task_button)
        refresh = theme.button("", tip="刷新文献库  F5", slot=self.boot)
        refresh.setFixedWidth(36)
        refresh.setShortcut(QtGui.QKeySequence("F5"))
        refresh.setAccessibleName("刷新")
        refresh.setObjectName("chrome")
        refresh.setIcon(icon("refresh"))
        first.addWidget(refresh)
        import_menu = QtWidgets.QMenu(self)
        import_menu.addAction("导入目录…", lambda: imports_mod.import_folder(self))
        import_menu.addAction("导入PDF", lambda: imports_mod.import_pdf(self))
        import_button = theme.button("导入", "primary")
        import_button.setIcon(icon("plus", "white"))
        import_button.setMenu(import_menu)
        first.addWidget(import_button)
        more = QtWidgets.QMenu(self)
        more_button = theme.button("", tip="更多操作")
        more_button.setFixedWidth(44)
        more_button.setAccessibleName("更多")
        more_button.setIcon(icon("more"))
        more_button.setObjectName("chrome")
        more_button.setMenu(more)
        first.addWidget(more_button)
        self.detail_button = self._pane_button("right", "详情栏", "Ctrl+Shift+D", first)
        # 「停止服务」用文字而不是电源符号 ⏻:那个字形 Windows 自带的字体里没有,只会显示成方框
        self.b_shutdown = theme.button(
            "停止服务", "danger", "停止后台服务:取消进行中的下载、关闭专用 Chrome、退出服务并释放数据库锁。"
            "关窗口之前点这里,就不会留下后台进程", slot=self.shutdown_service)
        self.b_shutdown.setParent(self)
        self.b_shutdown.hide()
        for caption, slot in (
            ("清空搜索", self.clear_search),
            ("保存当前筛选为智能分组", lambda: self._smart_dialog(current=True)),
            ("审核队列", self.open_review),
            ("重复处理", self.open_dups),
            ("文献库体检", self.open_quality),
            ("库管理", self.open_library_actions),
            ("版本与更新", self.open_updates),
            ("键盘快捷键", self.show_shortcuts),
        ):
            more.addAction(caption, slot)
        self.chainbar_action = more.addAction("获取链路")
        self.chainbar_action.setCheckable(True)
        more.addSeparator()
        more.addAction("停止服务", self.b_shutdown.click)
        self.root.addWidget(top)

        # ---- 获取链路栏
        bar_tip = ("取 PDF 的方式叫「获取链路」,可以有多条。这里选中的先走;勾选「失败后换下一条」后,"
                   "没拿到的文献自动交给其余链路。往 extensions/acquire/ 新放的链路文件点 ↻ 即可出现,不用重启服务。")
        self.chainbar = QtWidgets.QFrame()
        self.chainbar.setObjectName("bar")
        self.chainbar.setToolTip(bar_tip)
        chain_layout = QtWidgets.QVBoxLayout(self.chainbar)
        chain_layout.setContentsMargins(16, 7, 16, 7)
        chain_layout.setSpacing(5)
        crow = QtWidgets.QHBoxLayout()
        chain_layout.addLayout(crow)
        crow.setSpacing(8)
        crow.addWidget(theme.label("获取链路"))
        self.chain_select = QtWidgets.QComboBox()
        self.chain_select.setMinimumWidth(155)
        self.chain_select.setMaximumWidth(440)
        self.chain_select.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.chain_select.currentIndexChanged.connect(lambda *_: self._chain_picked())
        crow.addWidget(self.chain_select, 1)
        refresh_chains = theme.tool_button("", "重新扫描获取链路，无需重启服务",
                                           slot=lambda: self.refresh_chains())
        refresh_chains.setIcon(icon("refresh"))
        refresh_chains.setAccessibleName("重新扫描获取链路")
        refresh_chains.setFixedWidth(36)
        crow.addWidget(refresh_chains)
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
        crow.addStretch(1)
        chain_layout.addWidget(self.chain_note)
        self.chainbar.setVisible(False)
        self.chainbar_action.toggled.connect(lambda on: self.chainbar.setVisible(on and bool(self.chains)))
        self.root.addWidget(self.chainbar)

        # ---- 批量操作栏(有勾选才出现)
        self.bulkbar = QtWidgets.QFrame()
        self.bulkbar.setObjectName("bulk")
        self.bulk_layout = QtWidgets.QBoxLayout(QtWidgets.QBoxLayout.TopToBottom, self.bulkbar)
        self.bulk_layout.setContentsMargins(16, 8, 16, 8)
        self.bulk_layout.setSpacing(12)
        brow = QtWidgets.QHBoxLayout()
        self.bulk_layout.addLayout(brow)
        brow.setSpacing(8)
        self.bulk_count = theme.label("已选 0", "chip")
        brow.addWidget(self.bulk_count)
        download = theme.button("批量获取全文", "primary", "按所选获取链路下载",
                                slot=lambda: self.acquire.start(set(self.checked)))
        download.setIcon(icon("download", "white"))
        brow.addWidget(download)
        brow.addWidget(theme.button("批量转MD", tip="仅处理缺少 Markdown 的已选文献",
                                    slot=lambda: self.acquire.start_bulk_convert(set(self.checked))))
        brow.addWidget(theme.button("CDP批量下载", tip="通过浏览器获取缺少 PDF 的文献",
                                    slot=lambda: self.acquire.start_cdp(set(self.checked))))
        brow.addStretch(1)
        groups = QtWidgets.QHBoxLayout()
        groups.setSpacing(6)
        self.bulk_layout.addLayout(groups)
        self.bk_group = QtWidgets.QComboBox()
        self.bk_group.setMinimumWidth(140)
        self.bk_group.setMaximumWidth(190)
        self.bk_group.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.bk_group.setAccessibleName("批量操作的目标分组")
        groups.addWidget(self.bk_group)
        groups.addWidget(theme.button("加入", slot=lambda: self.bulk_group("add")))
        groups.addWidget(theme.button("移出", slot=lambda: self.bulk_group("remove")))
        groups.addSpacing(12)
        remove = theme.button("批量移除", tip="移除所选文献，可选择同时删除托管附件副本",
                              slot=self.bulk_remove)
        remove.setObjectName("remove-items")
        groups.addWidget(remove)
        groups.addWidget(theme.button("取消选择", tip="列表内可按 Esc", slot=self.clear_checked))
        groups.addStretch(1)
        self.bulkbar.setVisible(False)
        self.root.addWidget(self.bulkbar)

        # ---- three panes
        self.split = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        self.split.setObjectName("workspace")
        self.split.setHandleWidth(3)
        self.split.setChildrenCollapsible(False)
        self.sidebar = Sidebar()
        self.sidebar.add_action("任务中心", self.open_task_center, top=True)
        self.sidebar.add_action("在线搜索(Elsevier)", self.open_elsevier)
        self.sidebar.add_action("知识库问答", self.open_kb)
        self.sidebar.add_action("设置", self.open_settings)
        self.sidebar.navigated.connect(self._navigated)
        self.sidebar.group_toggled.connect(self._group_toggled)
        self.sidebar.new_group.connect(self.new_group)
        self.sidebar.new_smart_group.connect(self.new_smart_group)
        self.sidebar.rename_group.connect(self.rename_group)
        self.sidebar.delete_group.connect(self.delete_group)
        self.split.addWidget(self.sidebar)

        listp = QtWidgets.QWidget()
        listp.setMinimumWidth(432)
        self.list_pane = listp
        lv = QtWidgets.QVBoxLayout(listp)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(6)
        head = QtWidgets.QHBoxLayout()
        head.setContentsMargins(16, 12, 12, 8)
        head.setSpacing(7)
        self.sort_box = QtWidgets.QComboBox()
        for value, text in texts.SORT_OPTIONS:
            self.sort_box.addItem(text, value)
        self.sort_box.setCurrentIndex(0)
        self.sort_box.setMinimumWidth(96)
        self.sort_box.setAccessibleName("文献排序")
        self.sort_box.currentIndexChanged.connect(lambda *_: self._sort_picked())
        self.list_title = theme.label("全部文献", "title")
        self.list_title.setSizePolicy(QtWidgets.QSizePolicy.Preferred, QtWidgets.QSizePolicy.Preferred)
        self.list_title.setMinimumWidth(78)
        self.list_title.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        head.addWidget(self.list_title)
        self.list_count = theme.label("", "result-count")
        head.addWidget(self.list_count)
        head.addStretch(1)
        quick = QtWidgets.QMenu(self)
        quick.addAction("勾选当前列表", lambda: self.select_all(True))
        quick.addAction("取消勾选", self.clear_checked)
        for field, want, text in texts.QUICK_SELECTS:
            quick.addAction(text, lambda _checked=False, f=field, w=want: self.quick_select(f, w))
        filter_button = theme.button("快捷选择", tip="按附件状态勾选文献，或勾选整个列表")
        self.quick_button = filter_button
        filter_button.setMenu(quick)
        filter_button.setMinimumWidth(88)
        head.addWidget(filter_button)
        head.addWidget(self.sort_box)
        self.view_toggle = theme.button("紧凑表格", tip="切换文献列表与紧凑表格")
        self.view_toggle.setMinimumWidth(78)
        head.addWidget(self.view_toggle)
        lv.addLayout(head)
        self.search_bar = QtWidgets.QFrame()
        self.search_bar.setObjectName("bar")
        summary = QtWidgets.QHBoxLayout(self.search_bar)
        summary.setContentsMargins(18, 5, 12, 5)
        self.query_label = theme.label("")
        self.query_label.setSizePolicy(QtWidgets.QSizePolicy.Ignored, QtWidgets.QSizePolicy.Preferred)
        summary.addWidget(self.query_label, 1)
        self.reset_query = theme.button("清除搜索", slot=self.clear_search)
        summary.addWidget(self.reset_query)
        self.search_bar.hide()
        lv.addWidget(self.search_bar)
        self.model = PaperTableModel()
        self.table = PaperTable(self.model)
        self.table.clicked_paper.connect(self._row_clicked)
        self.table.setAccessibleName("文献列表")
        self.table.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._paper_menu)
        self.table.doubleClicked.connect(self._activate_paper)
        for keys, action in (("Ctrl+A", lambda: self.select_all(True)),
                             ("Esc", self.clear_checked)):
            shortcut = QtGui.QShortcut(QtGui.QKeySequence(keys), self.table)
            shortcut.setContext(QtCore.Qt.WidgetShortcut)
            shortcut.activated.connect(action)
        self.table.ticked.connect(self._ticked)
        self.table.acquire_paper.connect(lambda pid: self.acquire.start([pid]))
        self.table.header.toggled.connect(self.select_all)
        self.view_toggle.clicked.connect(self._toggle_table_mode)
        if self.store.get("lh.library.compact") == "1":
            self._toggle_table_mode()
        lv.addWidget(self.table, 1)
        self.empty = theme.label("没有符合条件的文献", "hint")
        self.empty.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        self.empty.setVisible(False)
        self.empty.setMinimumHeight(48)
        lv.addWidget(self.empty)
        self.first_import = theme.button("导入第一份 PDF", "primary", slot=lambda: imports_mod.import_pdf(self))
        self.first_import.hide()
        lv.addWidget(self.first_import, 0, QtCore.Qt.AlignHCenter)
        self.retry_list = theme.button("重新加载", slot=self.load_papers)
        self.retry_list.hide()
        lv.addWidget(self.retry_list, 0, QtCore.Qt.AlignHCenter)
        self.list_footer = theme.label("", "list-footer", wrap=True)
        lv.addWidget(self.list_footer)
        self.split.addWidget(listp)
        listp.installEventFilter(self)

        self.detail = DetailPane(self)
        save = QtGui.QShortcut(QtGui.QKeySequence("Ctrl+S"), self.detail)
        save.setContext(QtCore.Qt.WidgetWithChildrenShortcut)
        save.activated.connect(self.detail.save)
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
        if self.data_root is not None:
            path = Path(self.data_root)
            current = theme.button(f"当前库  {path.name or path.anchor}", tip=str(path),
                                   slot=self.open_library_actions)
            current.setObjectName("library-location")
            current.setIcon(icon("folder"))
            current.setMaximumWidth(270)
            self.statusBar().addWidget(current)
        self.conn = theme.label("", "connection")
        self.statusBar().addPermanentWidget(self.conn)
        self.set_online(True)

    def eventFilter(self, watched, event):
        if watched is getattr(self, "list_pane", None) and event.type() == QtCore.QEvent.Resize:
            self._fit_list_header(event.size().width())
        return super().eventFilter(watched, event)

    def _fit_list_header(self, width):
        # The splitter can make the list narrow even on a large desktop.
        narrow = width < 540
        self.list_count.setVisible(not narrow)
        self.quick_button.setMinimumWidth(68 if narrow else 88)
        self.quick_button.setText("勾选" if narrow else "快捷选择")
        self.view_toggle.setMinimumWidth(58 if narrow else 78)
        if self.table.compact:
            self.view_toggle.setText("列表" if narrow else "文献列表")
        else:
            self.view_toggle.setText("表格" if narrow else "紧凑表格")

    def _toggle_table_mode(self) -> None:
        compact = not self.table.compact
        self.table.set_compact(compact)
        self._fit_list_header(self.list_pane.width())
        self.store.set("lh.library.compact", "1" if compact else "0")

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
        endpoint = "本地服务" if self.data_root is not None else self.base_url
        self.conn.setToolTip(self.base_url)
        self.conn.setText(f"● 已连接 {endpoint}" if ok else f"○ 服务不可达 {endpoint}")
        self.conn.setStyleSheet("color:#197565;" if ok else f"color:{theme.BAD};")

    def toast(self, msg: str, is_err: bool = False) -> None:
        if not self.closing:
            toast(self, msg, is_err)

    def _confirm(self, text: str) -> bool:
        return confirm(self, text)

    # ================================================================ boot & refresh
    def boot(self) -> None:
        self.refresh_stats()
        self.refresh_papers()
        self.refresh_jobs()
        self.refresh_groups()
        self.load_chains()            # 获取链路下拉框(失败不影响其余功能,按钮退回原行为)
        self._job_timer.start()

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
        self._smart_options = {
            "year": [str(y["year"]) for y in s.get("years") or []],
            "tag": [t["name"] for t in s.get("tags") or []],
        }
        self.sidebar.set_stats(s)
        self.sidebar.mark_active(self.filter)

    def refresh_papers(self) -> None:
        self.load_papers()

    def refresh_jobs(self) -> None:
        if self._stopping or self.closing or self._jobs_loading:
            return
        self._jobs_loading = True

        def job() -> list:
            result = self.api.get(paths.TASKS, status=self._ACTIVE_TASKS, limit=50, timeout=2.0)
            return result.get("tasks") or []

        def done(tasks: list) -> None:
            self._jobs_loading = False
            awaiting = sum(task.get("status") == "awaiting_user" for task in tasks)
            caption = f"待处理 · {awaiting}" if awaiting else (
                f"任务中心 · {len(tasks)}" if tasks else "任务中心")
            self.task_button.setText(caption)
            self.task_button.setToolTip(f"打开任务中心，{awaiting} 项任务需要处理")
            theme.set_prop(self.task_button, "warning" if awaiting else "")
            self.sidebar.set_jobs(tasks)

        def failed(_error) -> None:
            self._jobs_loading = False

        self.run("读取任务状态", job, done=done, fail=failed)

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
        self._list_request += 1
        request = self._list_request
        self.search_bar.setVisible(bool(self.query))
        self.query_label.setText(f"搜索  “{self.query}”")
        self.query_label.setToolTip(self.query)
        self.retry_list.hide()
        self.first_import.hide()
        self.empty.hide()
        self.list_count.setText("读取中")
        self.list_footer.setText("正在读取文献…")

        def done(rows: list) -> None:
            if request != self._list_request:
                return
            if self.filter.group == "recent":
                by_id = {row["id"]: row for row in rows}
                rows = [by_id[pid] for pid in self._recent_papers() if pid in by_id]
            self._show_rows(rows)
            if any(g.get("inspection") and g["id"] == self.filter.group_id for g in self._groups):
                self.refresh_groups()
            self.first_import.setVisible(not rows and not self.query and self.filter.group == "all")

        def failed(error: Exception) -> None:
            if request != self._list_request:
                return
            self._show_rows([])
            self.list_count.setText("读取失败")
            self.empty.setText("读取文献失败，请重试")
            self.list_footer.setText("请确认本地服务正在运行，再点击重新加载。"
                                     if isinstance(error, ApiError) and error.status is None
                                     else str(error))

            self.retry_list.show()

        self.run("读取列表", lambda: self.api.get(paths.PAPERS, **params), done=done, fail=failed)

    def _show_rows(self, rows: list) -> None:
        self._rows = list(rows)
        self._last_checked_id = None
        self.model.set_rows(self._rows)
        current = self.model.row_of(self.selected_id) if self.selected_id is not None else None
        if current is None and self.selected_id is not None:
            self.select_paper(None)
        elif current is not None:
            self.table.setCurrentIndex(self.model.index(current, PaperTableModel.COL_TITLE))
        self.model.set_selected(self.selected_id)
        self.empty.setText("没有符合条件的文献" if self.query or self.filter.group != "all"
                           else "库中暂无文献，可从上方「导入」添加 PDF 或目录")
        self.table.setVisible(bool(rows))
        self.checked.intersection_update(r["id"] for r in rows)
        self.refresh_bulkbar()
        self.empty.setVisible(not rows)
        self.list_count.setText(f"{len(rows)} 篇")
        def linked(row, kind):
            return row.get(kind + "_linked", row.get(kind + "_status") == "available")

        pdf = sum(linked(row, "pdf") for row in rows)
        empty = sum(not linked(row, "pdf") and not linked(row, "md") for row in rows)
        indexed = sum(row.get("body_status") in ("indexed", "partial")
                      and (row.get("body_chars", 1) or 0) > 0 for row in rows)
        self.list_footer.setText(
            f"共 {len(rows)} 篇   ·   已关联 PDF {pdf}   ·   正文索引 {indexed}   ·   无附件 {empty}")
        self.list_footer.setToolTip(
            "统计当前列表。正文索引包括部分索引，无附件表示未关联 PDF 或 Markdown。"
            "检查可读性请打开「更多 → 文献库体检」。")

    def select_paper(self, pid: int | None) -> None:
        self._detail_request += 1
        request = self._detail_request
        self.selected_id = pid
        self.model.set_selected(pid)
        row = self.model.row_of(pid) if pid is not None else None
        if row is None:
            self.table.clearSelection()
        elif self.table.currentIndex().row() != row:
            self.table.setCurrentIndex(self.model.index(row, PaperTableModel.COL_TITLE))
        if pid != self.detail.paper_id:
            self.detail.show_empty()
        if pid is None:
            return

        def late(d: dict, _pid=pid) -> None:    # a slow answer for a paper already left
            if request == self._detail_request and _pid == self.selected_id:
                self.detail.show_paper(d)
        self.run("读取文献", lambda: self.api.get(paths.PAPER.format(pid)), done=late)

    def _row_clicked(self, pid: int) -> None:
        if self._narrow and self.sidebar_button.isChecked():
            self.detail_button.setChecked(True)
        self.select_paper(pid)

    def _search_edited(self, text: str) -> None:
        if not text and self.query:
            self.do_search()

    def do_search(self) -> None:
        query = self.search.text().strip()
        if query != self.query:
            self._show_rows([])
        self.query = query
        self.load_papers()

    def clear_search(self) -> None:
        self.search.clear()
        self.do_search()

    def _sort_picked(self) -> None:
        self.sort = self.sort_box.currentData() or "updated_desc"
        self.load_papers()

    def _navigated(self, flt: filters.Filter) -> None:
        if flt != self.filter:
            self._show_rows([])
        self.filter = flt
        self.list_title.setText("最近阅读" if flt.group == "recent" else flt.title)
        self.list_title.setToolTip(self.list_title.text())
        if self._narrow and self.sidebar_button.isChecked():
            self.sidebar_button.setChecked(False)
            self.detail_button.setChecked(self._wide_detail)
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
        self._last_checked_id = None
        self.refresh_bulkbar()

    def refresh_bulkbar(self) -> None:
        n = len(self.checked)
        self.bulkbar.setVisible(n > 0)
        self.bulk_count.setText(f"已选 {n}")
        self.model.set_checked(self.checked)
        self.bulk_count.setToolTip("只处理当前列表内勾选的文献")
        self.table.header.set_checked(bool(self._rows) and all(r["id"] in self.checked for r in self._rows))

    # ---- bulk operations ------------------------------------------------------
    def bulk_remove(self) -> None:
        ids = sorted(self.checked)
        if not ids:
            return
        del_files = w.confirm_with_option(
            self, f"从文献库移除当前列表中勾选的 {len(ids)} 篇文献？",
            "同时删除受管附件副本", "移除文献")
        if del_files is None:
            return

        def job() -> dict:
            return self.api.post(paths.PAPERS_DELETE_BATCH,
                                 {"paper_ids": ids, "delete_managed": del_files})

        def done(r: dict) -> None:
            ok_n = sum(1 for x in (r.get("results") or []) if not x.get("error"))
            self.toast(f"已移除 {ok_n}/{len(ids)}(受管附件删除={str(del_files).lower()};原文件未动)")
            self.checked.difference_update(ids)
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
        self._smart_dialog()

    def _smart_dialog(self, group=None, *, current=False) -> None:
        from .smart_groups import SmartGroupDialog
        dialog = SmartGroupDialog(self, group, current)
        accepted = dialog.exec()
        dialog.deleteLater()
        if not accepted:
            return
        body = dialog.body

        def job():
            if group:
                return self.api.patch(paths.GROUP.format(group["id"]), body)
            return self.api.post(paths.GROUPS, body)

        def done(_r):
            self.toast(f"已保存智能分组 {body['name']}")
            self.refresh_groups()
            if group and self.filter.group_id == group["id"]:
                self._navigated(filters.for_group(group["id"], body["name"]))
        self.run("保存智能分组", job, done=done)

    def rename_group(self, g: dict) -> None:
        if g.get("kind") == "smart":
            self._smart_dialog(g)
            return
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
        self.chainbar_action.setEnabled(bool(self.chains))
        self.chainbar.setVisible(bool(self.chains) and self.chainbar_action.isChecked())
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
    def open_task_center(self) -> None:
        try:
            from .task_center import TaskCenter
            TaskCenter(self.api, self).exec()
        except ImportError:
            self.toast("任务中心尚未安装", True)
        except Exception as e:
            self.toast(f"任务中心打开失败: {e}", True)

    def open_updates(self) -> None:
        from .updates import UpdateDialog
        UpdateDialog(self).exec()

    def open_quality(self) -> None:
        from .quality import QualityDialog
        dialog = QualityDialog(self.api, self)

        def locate(pid):
            self.detail_button.setChecked(True)
            self.select_paper(pid)
        dialog.locate.connect(locate)
        dialog.exec()
        self.refresh_groups()

    def open_library_actions(self) -> None:
        try:
            from .library_actions import LibraryActions
            dialog = LibraryActions(self.api, self)
            dialog.exec()
            if dialog.relocated:
                self.refresh_stats()
                self.refresh_groups()
                self.refresh_papers()
                if self.selected_id is not None:
                    self.select_paper(self.selected_id)
        except ImportError:
            self.toast("库管理尚未安装", True)
        except Exception as e:
            self.toast(f"库管理打开失败: {e}", True)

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

    def _recent_papers(self) -> list[int]:
        return [int(part) for part in (self.store.get("lh.library.recent") or "").split(",")
                if part.isascii() and part.isdecimal()]

    def note_read(self, pid: int) -> None:
        recent = [pid, *(p for p in self._recent_papers() if p != pid)]
        self.store.set("lh.library.recent", ",".join(map(str, recent[:100])))
        if self.filter.group == "recent":
            self.load_papers()

    # ================================================================ PDF
    def open_pdf(self, pid: int, _status=None) -> None:
        """「打开PDF」:用哪个看是用户的开关(app.pdf_reader);内置阅读器不行时退回系统默认程序。"""
        def job():
            how = self.api.setting("app.pdf_reader") or "builtin"
            if how != "builtin":
                return how, None, "", None
            try:
                import pymupdf
                data = self.api.get_bytes(paths.PAPER_PDF.format(pid))
                with pymupdf.open(stream=data, filetype="pdf") as check:   # is it a readable PDF at all?
                    check.page_count
                try:
                    state = self.api.get(paths.PAPER_READING.format(pid), timeout=8)
                except Exception as exc:
                    # A slow or older server must not prevent opening the PDF.
                    state = exc
                return how, data, "", state
            except ApiError:
                raise
            except Exception as e:                    # pymupdf missing, or not a readable PDF
                return how, None, f"{type(e).__name__}: {e}", None

        def done(out) -> None:
            how, data, why, state = out
            if data is not None:
                self.show_pdf_reader(pid, data, state)
                self.note_read(pid)
                return
            if how == "builtin":
                self.toast(f"内置阅读器不可用({why})——改用系统默认程序打开", True)
            self.open_external(paths.PAPER_PDF.format(pid))
        self.run("打开PDF", job, done=done)

    def show_pdf_reader(self, pid: int, data: bytes, state=None) -> None:
        old = self._pdf_readers.get(pid)
        if old is not None and old.isVisible():
            if old.pdf_sha256 == hashlib.sha256(data).hexdigest():
                old.raise_()
                old.activateWindow()
                return
            if not old.close():
                return
        row = next((r for r in self._rows if r["id"] == pid), None)
        title = (row or {}).get("title") or texts.basename((row or {}).get("folder")) or f"文献 #{pid}"
        url = paths.PAPER_PDF.format(pid)
        reader = PdfReader(data, title, api=self.api, paper_id=pid, reading_state=state,
                           open_external=lambda: self.open_external(url), parent=self)
        self._pdf_readers[pid] = reader
        reader.show()

    def open_external(self, path: str) -> None:
        """Open a local authenticated copy in the user's system reader.

        Passing a protected HTTP API URL directly to the OS drops the Bearer
        token. Download through the same Client first and open only the
        temporary, verified local copy.
        """
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory

        if not hasattr(self, "_reader_cache"):
            self._reader_cache = TemporaryDirectory(prefix="literaturehub-reader-", ignore_cleanup_errors=True)
        cache = Path(self._reader_cache.name)

        def job() -> Path:
            from tempfile import NamedTemporaryFile

            data = self.api.get_bytes(path)
            if not data.startswith(b"%PDF-"):
                raise ValueError("服务没有返回有效的 PDF")
            file = cache / f"{sha256(data).hexdigest()}.pdf"
            if not file.is_file():
                with NamedTemporaryFile(dir=cache, delete=False) as temp:
                    temporary = Path(temp.name)
                    try:
                        temp.write(data)
                    except BaseException:
                        temp.close()
                        temporary.unlink(missing_ok=True)
                        raise
                try:
                    temporary.replace(file)
                except PermissionError:
                    if not file.is_file():
                        raise
                finally:
                    temporary.unlink(missing_ok=True)
            return file

        def done(file: Path) -> None:
            if QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(file))):
                parts = path.strip("/").split("/")
                if len(parts) >= 2 and parts[-2].isascii() and parts[-2].isdecimal():
                    self.note_read(int(parts[-2]))
            else:
                self.toast(f"无法交给系统程序打开，文件已缓存于 {file}", True)

        self.run("准备系统阅读器", job, done=done)

    # ================================================================ stop / close
    def shutdown_service(self) -> None:
        if not self._confirm("关闭后台服务?\n\n· 取消进行中的 CDP 批量下载\n· 关闭专用 Chrome 窗口\n"
                             "· 退出后端服务并释放数据库锁\n\n之后即可放心关闭本窗口。"):
            return

        def job() -> None:
            try:
                self.api.post(paths.SHUTDOWN, {})
            except ApiError as exc:
                if exc.status is not None:
                    raise
                try:
                    self.api.get("/api/v1/health", timeout=1)
                except ApiError as probe:
                    if probe.status is None:
                        return
                raise exc
        self.run("关闭后台服务", job, done=lambda _out: self._service_stopped())

    def _service_stopped(self) -> None:
        self.set_online(False)          # first: the lamp must say the service is gone (it stops updating afterwards)
        self._stopping = True
        self._job_timer.stop()
        self.show_stopped_page()

    def show_stopped_page(self) -> None:
        page = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(page)
        v.addStretch(1)
        for text, name in (("服务已停止", "title"),
                           ("可以关闭本窗口。后台任务清理和释放数据库锁可能还需几秒。", ""),
                           ("下次使用:双击 start.bat(或 LiteratureHub.exe)", "hint")):
            lbl = theme.label(text, name)
            lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            v.addWidget(lbl)
        v.addStretch(1)
        self.setCentralWidget(page)
        self.cdp_panel.chip.setVisible(False)

    def _server_running_jobs(self) -> list[str]:
        """Include persistent tasks and legacy batches lacking task records."""
        names = []
        try:
            result = self.api.get(paths.TASKS, status=self._ACTIVE_TASKS, limit=50, timeout=2.0)
            tasks = result.get("tasks") or []
        except Exception:
            tasks = []
        names.extend(f"{task['task_type']} #{task['id']}" for task in tasks)
        covered = {task.get("legacy_job_id") for task in tasks}
        try:
            jobs = self.api.get(paths.JOBS, limit=50, timeout=2.0)
        except Exception:
            return names
        names.extend(f"{job.get('kind')} #{job.get('id')}" for job in jobs
                     if job.get("status") == "running" and job.get("id") not in covered)
        return names

    def _close_with_tasks(self, names: list[str]) -> str:
        title = f"有 {len(names)} 个任务还在进行"
        tasks = ", ".join(names)
        if not QtWidgets.QSystemTrayIcon.isSystemTrayAvailable():
            action = ("关窗口会结束程序并停止后台服务。仍要退出?" if self.owns_service
                      else "关窗口后它们的结果不会再显示。仍要关闭?")
            return "exit" if self._confirm(f"{title}:{tasks}\n\n{action}") else "cancel"
        box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, title, tasks, parent=self)
        box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
        box.setInformativeText("可隐藏窗口，让任务继续运行，并从系统托盘恢复窗口。")
        background = box.addButton("转入后台", QtWidgets.QMessageBox.ButtonRole.AcceptRole)
        exit_text = "退出并停止服务" if self.owns_service else "关闭窗口"
        quit_button = box.addButton(exit_text, QtWidgets.QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QtWidgets.QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(background)
        box.setEscapeButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        if clicked == background:
            return "background"
        return "exit" if clicked == quit_button else "cancel"

    def _hide_to_tray(self) -> None:
        if self._tray is None:
            icon = self.style().standardIcon(QtWidgets.QStyle.StandardPixmap.SP_DirHomeIcon)
            self._tray = QtWidgets.QSystemTrayIcon(icon, self)
            self._tray.setToolTip("LiteratureHub")
            menu = QtWidgets.QMenu(self)
            menu.addAction("显示文献库", self._restore_from_tray)
            menu.addAction("退出", self._quit_from_tray)
            self._tray.setContextMenu(menu)
            self._tray.activated.connect(self._tray_activated)
        self._tray.show()
        self.hide()
        self.cdp_panel.chip.hide()

    def _tray_activated(self, reason) -> None:
        if reason in (QtWidgets.QSystemTrayIcon.ActivationReason.Trigger,
                      QtWidgets.QSystemTrayIcon.ActivationReason.DoubleClick):
            self._restore_from_tray()

    def _restore_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()
        if self._tray is not None:
            self._tray.hide()

    def _quit_from_tray(self) -> None:
        self._restore_from_tray()
        self.close()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._stopping:                # the service is already gone: just close
            event.accept()
            return
        names = sorted(set(self.tasks.running()) - {"读取任务状态"})
        if self.owns_service:
            names = sorted(set(names) | set(self._server_running_jobs()))
        if names:
            choice = self._close_with_tasks(names)
            if choice == "background":
                self._hide_to_tray()
            if choice != "exit":
                event.ignore()
                return
        if self.detail.has_drafts() and not self._confirm("有文献草稿尚未保存。放弃草稿并退出？"):
            event.ignore()
            return
        for reader in list(self._pdf_readers.values()):
            if reader.isVisible() and not reader.close():
                event.ignore()
                return
        self._job_timer.stop()
        if self._tray is not None:
            self._tray.hide()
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
        self._fit_workspace()
        if self.cdp_panel.chip.isVisible():
            self.cdp_panel.place_chip()


def _data_root():
    from ...config import default_root
    return default_root()
