"""弹窗的公共部分。

页面上的 modal 盖住整个页面、不点外面就关;app 里对应**模态**对话框。但「模态」不等于「卡住」:
里面的加载、搜索、入库都放到工作线程(``load``),回到主线程才动界面——否则一个要跑几分钟的
「批量补全DOI」会把窗口冻住。
"""
from __future__ import annotations

from typing import Any, Callable

from PySide6 import QtWidgets

from ...api import friendly_error
from .. import theme


class Dialog(QtWidgets.QDialog):
    def __init__(self, win, title: str, width: int = 780, height: int = 560) -> None:
        super().__init__(win)
        self.win = win
        self.api = win.api
        self.setWindowTitle(title)
        self.resize(width, height)
        self.setModal(True)
        self._alive = False            # open right now? (a late answer must not repaint a closed box)

    def pop_up(self) -> None:
        self._alive = True
        self.show()
        self.raise_()
        self.activateWindow()

    def hideEvent(self, event) -> None:  # noqa: N802
        self._alive = False
        super().hideEvent(event)

    def showEvent(self, event) -> None:  # noqa: N802
        self._alive = True
        super().showEvent(event)

    def load(self, name: str, job: Callable[[], Any], done: Callable[[Any], None],
             fail: Callable[[Exception], None] | None = None) -> None:
        """Run `job` off the GUI thread; `done` only if this box is still open."""
        def ok(out: Any) -> None:
            if self._alive:
                done(out)

        def bad(e: Exception) -> None:
            if fail is not None:
                fail(e)
            else:
                self.win.toast(friendly_error(e, name), True)
        self.win.run(name, job, done=ok, fail=bad)


def head(title: str, close_slot) -> QtWidgets.QHBoxLayout:
    """Title on the left, ✕ on the right (the page's .modal-head)."""
    row = QtWidgets.QHBoxLayout()
    row.addWidget(theme.label(title, "title"))
    row.addStretch(1)
    row.addWidget(theme.tool_button("✕", "关闭", close_slot))
    return row


def card() -> tuple[QtWidgets.QFrame, QtWidgets.QVBoxLayout]:
    frame = QtWidgets.QFrame()
    frame.setObjectName("card")
    lay = QtWidgets.QVBoxLayout(frame)
    lay.setContentsMargins(10, 8, 10, 8)
    lay.setSpacing(4)
    return frame, lay


def scroll_body(width: int = 780) -> tuple[QtWidgets.QScrollArea, QtWidgets.QVBoxLayout]:
    """A scrolling column: the dialog fills it with rows built on the GUI thread."""
    scroll = QtWidgets.QScrollArea()
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
    body = QtWidgets.QWidget()
    lay = QtWidgets.QVBoxLayout(body)
    lay.setContentsMargins(0, 0, 4, 0)
    lay.setSpacing(6)
    lay.addStretch(1)
    scroll.setWidget(body)
    return scroll, lay


def clear(lay: QtWidgets.QVBoxLayout, keep_stretch: bool = True) -> None:
    """Empty a layout (its widgets are deleted a moment later)."""
    while lay.count():
        item = lay.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.hide()
            widget.deleteLater()
        elif item.layout() is not None:
            sub = item.layout()
            while sub.count():
                it = sub.takeAt(0)
                if it.widget() is not None:
                    it.widget().hide()
                    it.widget().deleteLater()
    if keep_stretch:
        lay.addStretch(1)


def set_badge(button: QtWidgets.QAbstractButton, on: bool) -> None:
    """The page highlighted a chosen button with the accent border."""
    button.setStyleSheet(f"border-color:{theme.ACCENT}; color:{theme.ACCENT};" if on else "")
