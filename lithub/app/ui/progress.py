"""进度窗:批量转MD、获取全文(纯 HTTP 链路)、老版批量获取都用它(与页面的 progress-modal 相同)。

不挡主窗口:可以「—」收起正文、可以「×」关掉(后台任务继续,完成后有通知);
「停止」只在能停的批次(获取链路的批次)才出现。方法名不叫 update——那是 QWidget 自己的(重绘)。
"""
from __future__ import annotations

from typing import Callable

from PySide6 import QtCore, QtWidgets

from ..logic.texts import progress_item_line
from . import theme


class ProgressDialog(QtWidgets.QDialog):
    def __init__(self, win) -> None:
        super().__init__(win)
        self.setWindowTitle("进度")
        self.setModal(False)
        self.resize(560, 380)
        self._stop: Callable[[], None] | None = None
        lay = QtWidgets.QVBoxLayout(self)
        head = QtWidgets.QHBoxLayout()
        self.title = theme.label("", "title")
        head.addWidget(self.title, 1)
        self.b_stop = theme.button("停止", tip="停止本批:正在处理的一篇做完,其余不再获取")
        self.b_stop.clicked.connect(lambda *_: self._on_stop())
        self.b_stop.setVisible(False)
        self.b_min = theme.tool_button("—", "最小化(收起列表)", lambda: self.toggle_body())
        self.b_close = theme.tool_button("×", "关闭弹窗(后台任务继续,完成后提示)", self.hide)
        for b in (self.b_stop, self.b_min, self.b_close):
            head.addWidget(b)
        lay.addLayout(head)
        self.body = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(self.body)
        v.setContentsMargins(0, 0, 0, 0)
        self.count = theme.label("0 / 0")
        v.addWidget(self.count)
        self.bar = QtWidgets.QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(18)
        v.addWidget(self.bar)
        self.items = QtWidgets.QTextBrowser()
        self.items.setMaximumHeight(220)
        v.addWidget(self.items, 1)
        lay.addWidget(self.body)

    # ---- the three calls an orchestration makes ------------------------------
    def show_progress(self, title: str, total: int) -> None:
        self.title.setText(title)
        self.count.setText(f"0 / {total}")
        self.bar.setRange(0, max(total, 1))
        self.bar.setValue(0)
        self.items.setHtml("")
        self.show()
        self.raise_()

    def set_progress(self, done: int, total: int, items: dict | None, current=None,
                     sources: dict | None = None) -> None:
        self.count.setText(f"{done} / {total}（正在处理 #{current}）" if current is not None else f"{done} / {total}")
        self.bar.setRange(0, max(total, 0))
        self.bar.setValue(max(0, min(done, total)) if total else 0)
        if items:
            rows = []
            for pid, st in items.items():
                icon, text, detail = progress_item_line(pid, st, sources)
                rows.append(f"<div>{icon} #{pid} {theme.escape(str(text))}"
                            + (f"<span style='color:{theme.SUB}'> — {theme.escape(detail)}</span>" if detail else "")
                            + "</div>")
            self.items.setHtml("".join(rows))

    def set_stop(self, on_stop: Callable[[], None] | None) -> None:
        self._stop = on_stop
        self.b_stop.setVisible(on_stop is not None)

    def hide_view(self) -> None:
        self.hide()

    # ---- small things --------------------------------------------------------
    def _on_stop(self) -> None:
        if self._stop is not None:
            self._stop()

    def toggle_body(self) -> None:
        shown = not self.body.isVisible()
        self.body.setVisible(shown)
        self.b_min.setText("—" if shown else "□")
