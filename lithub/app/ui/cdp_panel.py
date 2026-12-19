"""CDP 批量任务面板:整个批次只有这一个面板(与页面的 cdp-task-panel 相同)。

进度、当前篇状态、浏览器里看到的内容、以及所有按钮永远在一起。「跳过本篇」从这篇开始的那一刻
起就可用——一篇文献会不会卡住(要钱 / 要注册)得进去才知道,按钮必须当场就在,静默失败因此不成立。
按钮由后端 ``pending.actions`` 决定(继续 / 重试 / 跳过本篇 / 结束整批);跳过只作用于当前篇,
跨批次跳过该出版商要靠勾「记住」。

它是主窗口底部的一个停靠栏;「收起」后变成右下角一个悬浮按钮,需要人确认时把主窗口提到前面。
"""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets

from .. import paths
from ..logic.texts import CDP_STATUS_HINT, PANEL_ACTION_TEXT, REMEMBER_KINDS, VERDICT_TEXT, base_of, cdp_item_line
from . import theme
from .widgets import confirm

_HINT = ("在 Chrome 窗口里查看该页面:登录 / 过验证 / 购买之后点\"重试本篇\"让它再来一次;"
         "\"跳过本篇\"只影响这一篇(同一出版商的后续文献仍会单独询问)。拿不到全文的"
         "文献会静默失败,你随时可以点\"跳过本篇\"兜底。")


class CdpPanel(QtWidgets.QDockWidget):
    def __init__(self, win) -> None:
        super().__init__("CDP 批量下载", win)
        self.win = win
        self.setObjectName("cdpTaskPanel")
        self._bid: int | None = None
        self._act_key = ""
        self._pend: dict | None = None
        self._last: dict = {}              # the last poll result: what the collapsed chip shows
        self._brought_forward = ""
        content = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(content)
        v.setContentsMargins(10, 6, 10, 8)
        v.setSpacing(6)
        head = QtWidgets.QHBoxLayout()
        head.addWidget(theme.label("CDP 批量下载", "title"))
        self.count = theme.label("", "hint")
        head.addWidget(self.count)
        head.addStretch(1)
        self.b_min = theme.button("收起", "muted", "收起成右下角的悬浮按钮(批次继续)", lambda: self.collapse(True))
        self.b_stop = theme.button("结束整批", "danger", slot=self.stop_batch)
        head.addWidget(self.b_min)
        head.addWidget(self.b_stop)
        v.addLayout(head)
        self.bar = QtWidgets.QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(8)
        v.addWidget(self.bar)
        self.current = QtWidgets.QWidget()
        self.current_lay = QtWidgets.QVBoxLayout(self.current)
        self.current_lay.setContentsMargins(0, 0, 0, 0)
        v.addWidget(self.current)
        box = QtWidgets.QVBoxLayout()
        box.setSpacing(2)
        box.addWidget(theme.label("逐篇状态", "hint"))
        self.items = QtWidgets.QTextBrowser()
        self.items.setMaximumHeight(200)
        box.addWidget(self.items, 1)
        v.addLayout(box, 1)
        self.note = theme.label("", "note", wrap=True)
        v.addWidget(self.note)
        self.setWidget(content)
        # no native dock title: the panel has its own header, two title bars in a row is one too many
        self.setTitleBarWidget(QtWidgets.QWidget())
        win.addDockWidget(QtCore.Qt.DockWidgetArea.BottomDockWidgetArea, self)
        self.hide()

        # collapsed: a floating button at the window's bottom-right corner
        self.chip = QtWidgets.QToolButton(win)
        self.chip.setWindowFlags(QtCore.Qt.WindowType.Tool | QtCore.Qt.WindowType.FramelessWindowHint
                                  | QtCore.Qt.WindowType.WindowDoesNotAcceptFocus)
        self.chip.setStyleSheet("background:#1f2937; color:white; border:none; border-radius:16px;"
                                "padding:8px 14px; font-size:13px;")
        self.chip.clicked.connect(lambda *_: self.collapse(False))
        self.chip.setVisible(False)

    # ---- lifecycle ------------------------------------------------------------
    def start(self, batch_id: int, total: int) -> None:
        self._bid = batch_id
        self._act_key = ""
        self._pend = None
        self._brought_forward = ""
        self.count.setText(f"0 / {total}")
        self.bar.setRange(0, max(total, 1))
        self.bar.setValue(0)
        self._set_waiting()
        self.items.setHtml("")
        self.note.setText("")
        self.b_stop.setEnabled(True)
        self.collapse(False)
        self.show()

    def _set_waiting(self) -> None:
        self._clear(self.current_lay)
        lbl = theme.label("准备下一篇…(无需操作)", "hint")
        lbl.setContentsMargins(6, 6, 6, 6)
        self.current_lay.addWidget(lbl)
        self._fit_current(40)

    def _fit_current(self, floor: int = 240) -> None:
        """The card area is as tall as its content needs at this window width. Word-wrapped labels
        report no usable minimum of their own - without this the whole area collapses to a strip
        and the current paper's buttons are nowhere to be seen."""
        self.current.setMinimumHeight(
            max(floor, self.current_lay.heightForWidth(max(400, self.win.width() - 60))))

    def hide_panel(self) -> None:
        self.hide()
        self.chip.setVisible(False)
        self._bid = None
        self._act_key = ""
        self._last = {}

    def collapse(self, flag: bool) -> None:
        if flag:
            self.hide()
            if self._bid is not None and self._last:
                self.chip.setText(self._chip_text(self._last))    # right away, not at the next poll
            self.place_chip()
            self.chip.setVisible(True)
        else:
            self.chip.setVisible(False)
            self.show()

    def _chip_text(self, p: dict) -> str:
        """What the floating button says while the panel is collapsed."""
        pend = p.get("pending") or None
        text = f"CDP {p.get('done') or 0}/{p.get('total') or 0}"
        if pend and pend.get("kind") != "running":
            text += " · 需要你确认(点击展开)"
        return text

    def place_chip(self) -> None:
        geo = self.win.frameGeometry()
        self.chip.adjustSize()
        self.chip.move(geo.x() + geo.width() - self.chip.width() - 16,
                       geo.y() + geo.height() - self.chip.height() - 16)

    def mark_error(self, p: dict) -> None:
        self._clear(self.current_lay)
        box = QtWidgets.QFrame()
        box.setObjectName("errbox")
        h = QtWidgets.QHBoxLayout(box)
        h.setContentsMargins(10, 10, 10, 10)
        h.addWidget(theme.label(str(p.get("detail") or "批次出错"), "note", wrap=True))
        self.current_lay.addWidget(box)
        self._fit_current(80)
        self.b_stop.setEnabled(False)

    def bring_forward(self, key: str) -> None:
        """需要人确认时把主窗口提到前面(每个新卡片只提一次,不每 2 秒抢一次焦点)。"""
        if key == self._brought_forward:
            return
        self._brought_forward = key
        win = self.win
        if win.isMinimized():
            win.showNormal()
        win.raise_()
        win.activateWindow()

    # ---- the poll result ------------------------------------------------------
    def update_panel(self, p: dict) -> None:
        if p.get("batch_id") is not None:
            self._bid = p["batch_id"]
        d, t = p.get("done") or 0, p.get("total") or 0
        self._last = p
        self.count.setText(f"{d} / {t}" + (f"（正在处理 #{p.get('current')}）" if p.get("current") else ""))
        self.bar.setRange(0, max(t, 1))
        self.bar.setValue(min(d, t) if t else 0)

        pend = p.get("pending") or None
        self._pend = pend
        items = p.get("items") or {}
        live = (items.get(str(pend["paper_id"])) if pend else None) or (pend or {}).get("stage") or ""
        key = (f"{pend['paper_id']}:{','.join(pend.get('actions') or [])}:{pend.get('kind')}"
               if pend else "")
        if pend and key == self._act_key:
            lbl = self.current.findChild(QtWidgets.QLabel, "cdpLive")
            if lbl is not None:
                lbl.setText(self._live_text(live, pend))
        elif pend:
            self._act_key = key
            self._build_card(pend, live)
            if pend.get("kind") != "running":       # it is waiting for a human: make sure they see it
                self.bring_forward(key)
        else:
            self._act_key = ""
            self._set_waiting()

        if self.chip.isVisible():
            self.chip.setText(self._chip_text(p))
        self.items.setHtml("".join(
            f"<div>{theme.escape(cdp_item_line(pid, st))}</div>" for pid, st in items.items()))
        skipped = len(p.get("skipped") or [])
        hosts = list((p.get("unsupported_seen") or {}).keys())
        self.note.setText((f"已跳过 {skipped} 篇(归入「不可获取-无权限/需付费」)。" if skipped else "")
                          + (f"未收录出版商 {len(hosts)} 家: {', '.join(hosts)}。" if hosts else ""))

    def _live_text(self, live, pend: dict) -> str:
        base = base_of(live)
        text = CDP_STATUS_HINT.get(base) or str(live or "") or "—"
        return text + (f" · 已尝试 {pend.get('attempts')} 次" if (pend.get("attempts") or 0) > 1 else "")

    # ---- the current paper's card ---------------------------------------------
    def _build_card(self, pend: dict, live) -> None:
        self._clear(self.current_lay)
        page = pend.get("page") or {}
        card = QtWidgets.QFrame()
        card.setObjectName("card")
        v = QtWidgets.QVBoxLayout(card)
        v.setContentsMargins(10, 8, 10, 8)
        v.setSpacing(3)
        grid = QtWidgets.QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setColumnStretch(1, 1)

        def line(row: int, name: str, widget: QtWidgets.QWidget) -> None:
            grid.addWidget(theme.label(name, "hint"), row, 0)
            grid.addWidget(widget, row, 1)

        line(0, "文献", theme.label(str(pend.get("title") or ""), wrap=True))
        line(1, "DOI", theme.label(str(pend.get("doi") or "—"), wrap=True))
        publisher = f"{pend.get('publisher') or '未知'}" + (f" ({pend.get('host')})" if pend.get("host") else "")
        line(2, "出版商", theme.label(publisher, wrap=True))
        self.live = theme.label(self._live_text(live, pend), "cdpLive", wrap=True)
        line(3, "状态", self.live)
        line(4, "浏览器", theme.label(str(page.get("url") or "—"), "hint", wrap=True))
        line(5, "页面标题", theme.label(str(page.get("title") or "—"), "hint", wrap=True))
        v.addLayout(grid)
        v.addWidget(theme.label(_HINT, "hint", wrap=True))

        # remember this paper?
        known = (pend.get("known_skip") or {}).get("kind")
        self.remember = None
        self.remember_kind = None
        if known:
            box = QtWidgets.QFrame()
            box.setObjectName("warnbox")
            h = QtWidgets.QHBoxLayout(box)
            h.setContentsMargins(8, 8, 8, 8)
            text = (f"已记住「这篇文献」= {VERDICT_TEXT.get(known, known)} "
                    f"({(pend.get('known_skip') or {}).get('reason') or ''}) — 以后批次不会再尝试它。")
            h.addWidget(theme.label(text, "note", wrap=True), 1)
            pid = pend["paper_id"]

            def forget() -> None:
                if not confirm(self, "撤销这篇文献的记住?以后批次会重新尝试它。"):
                    return

                def job() -> dict:
                    return self.win.api.delete(paths.PAPER_SKIP.format(pid))

                def done(_r: dict) -> None:
                    self.win.toast("已撤销这篇文献的记住")
                    self._act_key = ""            # next poll rebuilds the card

                def fail(e: Exception) -> None:
                    self.win.toast(f"撤销失败: {e}", True)
                self.win.run("撤销记住", job, done=done, fail=fail)
            h.addWidget(theme.button("撤销记住", slot=forget))
            v.addWidget(box)
        else:
            row = QtWidgets.QHBoxLayout()
            self.remember = QtWidgets.QCheckBox("记住这篇文献")
            self.remember_kind = QtWidgets.QComboBox()
            for value, text in REMEMBER_KINDS:
                self.remember_kind.addItem(text, value)
            row.addWidget(self.remember)
            row.addWidget(self.remember_kind)
            row.addWidget(theme.label("— 以后批次遇到这篇文献直接跳过(不影响同一出版商的其他文献)",
                                      "hint", wrap=True), 1)
            v.addLayout(row)

        actions = QtWidgets.QHBoxLayout()
        actions.addStretch(1)
        for act in pend.get("actions") or ["skip_paper", "cancel"]:
            prop = {"skip_paper": "muted", "cancel": "danger"}.get(act, "")
            b = theme.button(PANEL_ACTION_TEXT.get(act, act), prop)
            b.clicked.connect(lambda *_a, _act=act, _b=b: self._act(_act, _b))   # _b: bound now, not at click time
            actions.addWidget(b)
        v.addLayout(actions)
        self.current_lay.addWidget(card)
        self._fit_current()

    def _act(self, act: str, button: QtWidgets.QPushButton) -> None:
        """Send one decision. The panel does NOT close: the next poll shows this paper's
        outcome and then the next paper's card."""
        pend = self._pend or {}
        remember = bool(self.remember.isChecked()) if self.remember is not None else False
        kind = self.remember_kind.currentData() if self.remember_kind is not None else "other"
        bid = self._bid
        button.setEnabled(False)

        def job() -> dict:
            return self.win.api.post(paths.CDP_DECIDE.format(bid),
                                     {"paper_id": pend.get("paper_id"), "action": act,
                                      "remember": remember, "kind": kind})

        def fail(e: Exception) -> None:
            button.setEnabled(True)
            self.win.toast(f"发送失败: {e}", True)
        self.win.run("CDP 决定", job, fail=fail)

    def stop_batch(self) -> None:
        if not confirm(self, "结束整批?\n\n· 已完成的不受影响\n· 剩余文献标记为未处理(不是跳过)"):
            return
        pend = self._pend
        bid = self._bid

        def job() -> dict:
            return self.win.api.post(paths.CDP_DECIDE.format(bid),
                                     {"action": "cancel", "paper_id": pend.get("paper_id") if pend else None})

        def done(_r: dict) -> None:
            self.win.toast("已请求结束整批")

        def fail(e: Exception) -> None:
            self.win.toast(f"结束失败: {e}", True)
        self.win.run("结束整批", job, done=done, fail=fail)

    @staticmethod
    def _clear(lay: QtWidgets.QVBoxLayout) -> None:
        while lay.count():
            item = lay.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
