"""左栏:全部文献 / 按年份 / 标签 / 分组 / 无PDF / 无MD / 任务。"""
from __future__ import annotations

from typing import Any

from PySide6 import QtCore, QtWidgets

from ..logic import filters
from . import theme
from .icons import icon


_INK = "#add3dc"


class Sidebar(QtWidgets.QWidget):
    navigated = QtCore.Signal(object)          # logic.filters.Filter
    group_toggled = QtCore.Signal(object)      # the group dict (click again = clear)
    rename_group = QtCore.Signal(object)
    delete_group = QtCore.Signal(object)
    new_group = QtCore.Signal()
    new_smart_group = QtCore.Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setMinimumWidth(206)
        self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        scroll = QtWidgets.QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        body = QtWidgets.QWidget()
        body.setObjectName("sidebar-body")
        body.setAttribute(QtCore.Qt.WidgetAttribute.WA_StyledBackground)
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(12, 18, 12, 12)
        lay.setSpacing(4)
        self._nav: list[tuple[str, Any, QtWidgets.QToolButton]] = []
        self._group_buttons: dict[int, QtWidgets.QToolButton] = {}

        lay.addWidget(theme.label("文献库", "group-title"))
        self.btn_all, self.c_all = self._nav_row(lay, "全部文献", "all", None)
        self.btn_all.setChecked(True)
        self._nav_row(lay, "最近阅读", "recent", None)
        self.btn_nopdf, self.c_nopdf = self._nav_row(lay, "待获取全文", "nopdf", None)
        self.btn_nomd, self.c_nomd = self._nav_row(lay, "无 MD", "nomd", None)
        self.top_actions = QtWidgets.QVBoxLayout()
        lay.addLayout(self.top_actions)
        advanced = QtWidgets.QWidget()
        advanced_layout = QtWidgets.QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        toggle = theme.nav_button("更多筛选  ＋", "按年份或标签筛选，查看任务与连接器状态")
        toggle.setIcon(icon("filter", _INK))
        toggle.setCheckable(True)
        toggle.toggled.connect(advanced.setVisible)
        toggle.toggled.connect(lambda on: toggle.setText("收起筛选  −" if on else "更多筛选  ＋"))
        advanced.hide()
        self._section(advanced_layout, "按年份")
        self.box_years = QtWidgets.QVBoxLayout()
        advanced_layout.addLayout(self.box_years)
        self._section(advanced_layout, "标签")
        self.box_tags = QtWidgets.QVBoxLayout()
        advanced_layout.addLayout(self.box_tags)

        lay.addSpacing(12)
        head = QtWidgets.QHBoxLayout()
        head.setSpacing(3)
        head.addWidget(theme.label("我的分组", "group-title"))
        head.addStretch(1)
        for shape, tip, signal in (("plus", "新建手动分组", self.new_group),
                                   ("spark", "新建智能分组", self.new_smart_group)):
            button = theme.tool_button("", tip, signal.emit)
            button.setIcon(icon(shape, _INK))
            button.setAccessibleName(tip)
            head.addWidget(button)
        lay.addLayout(head)
        self.box_groups = QtWidgets.QVBoxLayout()
        lay.addLayout(self.box_groups)

        lay.addWidget(toggle)
        lay.addWidget(advanced)
        self._section(advanced_layout, "任务与连接器状态")
        self.jobs = theme.label("…", "hint", wrap=True)
        advanced_layout.addWidget(self.jobs)
        lay.addStretch(1)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)
        tools = QtWidgets.QFrame()
        tools.setObjectName("sidebar-tools")
        self.bottom_actions = QtWidgets.QVBoxLayout(tools)
        self.bottom_actions.setContentsMargins(12, 10, 12, 12)
        self.bottom_actions.setSpacing(2)
        outer.addWidget(tools)

    def add_action(self, caption: str, slot, top: bool = False) -> None:
        box = self.top_actions if top else self.bottom_actions
        button = theme.nav_button(caption, slot=slot)
        shape = {"在线搜索(Elsevier)": "search", "知识库问答": "chat",
                 "设置": "settings", "任务中心": "tasks"}.get(caption, "folder")
        button.setIcon(icon(shape, _INK))
        button.setIconSize(QtCore.QSize(18, 18))
        box.addWidget(button)

    # ---- building blocks ---------------------------------------------------
    def _section(self, lay, text: str) -> None:
        lbl = theme.label(text, "group-title")
        lay.addSpacing(8)
        lay.addWidget(lbl)

    def _nav_row(self, lay, text: str, kind: str, key, tip: str = ""):
        row = QtWidgets.QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        btn = theme.nav_button(text, tip)
        shape = {"all": "library", "recent": "clock", "nopdf": "download", "nomd": "file"}.get(kind)
        if shape:
            btn.setIcon(icon(shape, _INK))
            btn.setIconSize(QtCore.QSize(18, 18))
        btn.setCheckable(True)
        btn.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
        btn.clicked.connect(lambda *_: self._go(kind, key))
        count = theme.label("", "hint")
        count.setMinimumWidth(24)
        count.setAlignment(QtCore.Qt.AlignmentFlag.AlignRight | QtCore.Qt.AlignmentFlag.AlignVCenter)
        row.addWidget(btn, 1)
        row.addWidget(count, 0)
        lay.addLayout(row)
        self._nav.append((kind, key, btn))
        return btn, count

    def _go(self, kind: str, key) -> None:
        make = {"recent": lambda: filters.Filter(group="recent"),
                "year": lambda: filters.for_year(int(key)),
                "tag": lambda: filters.for_tag(str(key)),
                "nopdf": lambda: filters.Filter(group="nopdf", nopdf=True),
                "nomd": lambda: filters.Filter(group="nomd", nomd=True)}
        self.navigated.emit(make.get(kind, filters.Filter)())

    @staticmethod
    def _clear(lay) -> None:
        while lay.count():
            item = lay.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
            elif item.layout() is not None:
                Sidebar._clear(item.layout())

    # ---- data in -----------------------------------------------------------
    def set_stats(self, stats: dict) -> None:
        self.c_all.setText(str(stats.get("papers", 0)))
        self.c_nopdf.setText(str(stats.get("papers", 0) - stats.get("with_pdf", 0)))
        self.c_nomd.setText(str(stats.get("papers", 0) - stats.get("with_md", 0)))
        self._nav = [n for n in self._nav if n[0] not in ("year", "tag")]
        self._clear(self.box_years)
        for y in stats.get("years") or []:
            btn, count = self._nav_row(self.box_years, str(y["year"]), "year", y["year"])
            count.setText(str(y["n"]))
        self._clear(self.box_tags)
        tags = stats.get("tags") or []
        if not tags:
            self.box_tags.addWidget(theme.label("无标签", "muted"))
        for t in tags:
            btn, count = self._nav_row(self.box_tags, t["name"], "tag", t["name"])
            btn.setToolTip(t["name"])
            count.setText(str(t["n"]))

    def set_groups(self, groups: list[dict], active_id: int | None) -> None:
        self._clear(self.box_groups)
        self._group_buttons = {}
        if not groups:
            self.box_groups.addWidget(theme.label("暂无分组", "muted"))
        for g in groups:
            row = QtWidgets.QWidget()
            h = QtWidgets.QHBoxLayout(row)
            h.setContentsMargins(0, 0, 0, 0)
            h.setSpacing(3)
            smart = g.get("kind") == "smart"
            name = theme.nav_button(g["name"], g["name"] + (" (智能)" if g.get("kind") == "smart" else ""))
            name.setCheckable(True)
            name.setIcon(icon("spark" if smart else "folder", _INK))
            name.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Fixed)
            name.clicked.connect(lambda _checked=False, _g=g: self.group_toggled.emit(_g))
            count = theme.label("—" if g.get("count") is None else str(g["count"]), "hint")
            if g.get("inspection"):
                count.setToolTip("基于最近一次体检，打开分组时更新。横线表示尚未检查。")
            actions = theme.tool_button("", "分组操作")
            actions.setAccessibleName(f"{g['name']} 的分组操作")
            actions.setIcon(icon("more", _INK))
            menu = QtWidgets.QMenu(actions)
            menu.addAction("编辑名称和规则" if smart else "重命名", lambda _checked=False, item=g: self.rename_group.emit(item))
            menu.addAction("删除分组", lambda _checked=False, item=g: self.delete_group.emit(item))
            actions.setMenu(menu)
            actions.setPopupMode(QtWidgets.QToolButton.InstantPopup)
            for w in (name, count, actions):
                h.addWidget(w, 1 if w is name else 0)
            self._group_buttons[g["id"]] = name
            self.box_groups.addWidget(row)
        self.mark_group(active_id)

    def set_jobs(self, jobs: list[dict]) -> None:
        if jobs:
            self.jobs.setText("\n".join(f"#{j.get('id')} {j.get('task_type', j.get('kind'))} → {j.get('status')}" for j in jobs))
        else:
            self.jobs.setText("暂无任务")

    # ---- highlighting ------------------------------------------------------
    def mark_active(self, flt) -> None:
        """One view at a time: highlight the row the list is showing right now."""
        kind, key = flt.group, None
        if flt.group == "year":
            key = flt.year
        elif flt.group == "tags":
            key = flt.tag
        for k, kb, btn in self._nav:
            btn.setChecked(k == kind and kb == key)

    def mark_group(self, active_id: int | None) -> None:
        for gid, btn in self._group_buttons.items():
            btn.setChecked(gid == active_id)
