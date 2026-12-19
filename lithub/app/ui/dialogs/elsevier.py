"""Elsevier Scopus 在线搜索:搜 → 勾选 → 选目标分组 → 入库(与页面的 elsevier-modal 相同)。"""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from ... import paths
from ...api import friendly_error
from .. import theme
from .base import Dialog, clear, head, scroll_body


class ElsevierDialog(Dialog):
    def __init__(self, win) -> None:
        super().__init__(win, "Elsevier Scopus 在线搜索", width=880, height=660)
        self.state = {"query": "", "start": 0, "entries": []}
        self._checks: list[tuple[QtWidgets.QCheckBox, dict]] = []
        self.group: QtWidgets.QComboBox | None = None     # created with the first result page
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(head("Elsevier Scopus 在线搜索", self.close))
        search = QtWidgets.QHBoxLayout()
        self.query = QtWidgets.QLineEdit()
        self.query.setPlaceholderText("例如 TITLE-ABS-KEY(survey sampling)")
        self.query.returnPressed.connect(lambda: self.search(False))
        search.addWidget(self.query, 1)
        search.addWidget(theme.button("搜索", slot=lambda: self.search(False)))
        lay.addLayout(search)
        self.note = theme.label("", "hint", wrap=True)
        lay.addWidget(self.note)
        self.scroll, self.rows = scroll_body()
        lay.addWidget(self.scroll, 1)
        foot = QtWidgets.QHBoxLayout()
        self.b_more = theme.button("加载更多", slot=lambda: self.search(True))
        self.b_import = theme.button("入库所选", slot=self.import_selected)
        foot.addWidget(self.b_more)
        foot.addStretch(1)
        foot.addWidget(self.b_import)
        lay.addLayout(foot)
        self._set_import_button(0)
        self.b_more.setVisible(False)

    def pop_up(self) -> None:
        super().pop_up()
        self.note.setText("配额提醒:Elsevier 免费 2000 次/周,仅此人工搜索入口使用,不参与批量补全。")

    # ---- search -----------------------------------------------------------
    def search(self, append: bool) -> None:
        if not append:
            self.state["query"] = self.query.text().strip()
            self.state["start"] = 0
            self.state["entries"] = []
            clear(self.rows)
            self._checks = []
            self.note.setText("")
            if not self.state["query"]:
                return
        self.note.setText("搜索中…")
        body = {"query": self.state["query"], "start": self.state["start"], "count": 10}

        def job() -> dict:
            return self.api.post(paths.SEARCH_EXTERNAL, body)

        def done(r: dict) -> None:
            entries = r.get("entries") or []
            self.state["entries"] = (self.state["entries"] + entries) if append else entries
            self.state["start"] += len(entries)
            self.note.setText(f"共 {r.get('total', 0)} 条,已加载 {len(self.state['entries'])} 条")
            self.render_results()

        def fail(e: Exception) -> None:
            self.note.setText("")
            self.win.toast(friendly_error(e, "Scopus 搜索不可用"), True)
        self.load("Scopus 搜索", job, done, fail)

    def render_results(self) -> None:
        clear(self.rows)
        self._checks = []
        for e in self.state["entries"]:
            row, h = _row(self.rows)
            box = QtWidgets.QCheckBox()
            box.setChecked(True)
            box.stateChanged.connect(lambda *_: self._refresh_import_button())
            col = QtWidgets.QVBoxLayout()
            col.setSpacing(1)
            title = theme.label(e.get("title") or "(无标题)", wrap=True)
            title.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            meta = theme.label(f"{e.get('journal') or ''} {e.get('year') if e.get('year') is not None else ''}"
                               f" · 引用 {e.get('citedby') or 0}"
                               + (f" · {e.get('doi')}" if e.get("doi") else ""), "hint", wrap=True)
            col.addWidget(title)
            col.addWidget(meta)
            h.addWidget(box, 0, QtCore.Qt.AlignmentFlag.AlignTop)
            h.addLayout(col, 1)
            self._checks.append((box, e))
        # 入库后操作:目标分组
        row, h = _row(self.rows)
        h.addWidget(theme.label("入库后操作:"))
        self.group = QtWidgets.QComboBox()
        self.group.addItem("(不分组)", None)
        h.addWidget(self.group)
        h.addWidget(theme.label("入库文献将自动加入所选分组;搜索结果同时保存为\"在线检索\"分组",
                                "hint", wrap=True), 1)

        def groups() -> list:
            return self.api.get(paths.GROUPS, kind="manual")

        def fill(gs: list) -> None:
            for g in gs:
                self.group.addItem(g["name"], g["id"])
        self.load("读取分组", groups, fill, lambda _e: None)
        self.b_more.setVisible(len(self.state["entries"]) >= 10)
        self._refresh_import_button()

    def _set_import_button(self, n: int) -> None:
        self.b_import.setText(f"入库所选 ({n})" if n else "入库所选")
        self.b_import.setEnabled(n > 0)

    def _refresh_import_button(self) -> None:
        self._set_import_button(sum(1 for box, _e in self._checks if box.isChecked()))

    # ---- import -----------------------------------------------------------
    def import_selected(self) -> None:
        picked = [e for box, e in self._checks if box.isChecked()]
        if not picked:
            return
        self.b_import.setEnabled(False)
        gid = self.group.currentData() if self.group is not None else None

        def job() -> dict:
            r = self.api.post(paths.IMPORT_ELSEVIER, {"entries": picked, "fetch_abstract": True})
            # phase-7b: add imported papers to the target group if one was selected
            moved = 0
            if gid and r.get("imported"):
                dois = [x.get("doi") for x in r["imported"] if x.get("doi")]
                if dois:
                    self.api.post(paths.SEARCH_GROUP_MOVE.format(0),
                                  {"target_group_id": int(gid), "dois": dois, "move": False})
                    moved = len(dois)
            return {"r": r, "moved": moved}

        def done(out: dict) -> None:
            r = out["r"]
            self.win.toast(f"入库 {len(r.get('imported') or [])} 篇; "
                           f"跳过 {len(r.get('skipped') or [])} 篇; "
                           f"摘要错误 {len(r.get('errors') or [])}")
            if out["moved"]:
                self.win.toast(f"已将 {out['moved']} 篇加入分组")
            self.close()
            self.win.refresh_stats()
            self.win.refresh_papers()
            self.win.refresh_groups()

        def fail(e: Exception) -> None:
            self.win.toast("入库失败: " + str(e), True)
            self._refresh_import_button()
        self.load("入库所选", job, done, fail)


def _row(lay: QtWidgets.QVBoxLayout) -> tuple[QtWidgets.QFrame, QtWidgets.QHBoxLayout]:
    row = QtWidgets.QFrame()
    row.setObjectName("card")
    h = QtWidgets.QHBoxLayout(row)
    h.setContentsMargins(8, 6, 8, 6)
    lay.insertWidget(lay.count() - 1, row)      # before the trailing stretch
    return row, h
