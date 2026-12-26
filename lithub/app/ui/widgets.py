"""小部件与通用对话框:确认 / 输入、通知条、开关、表头的全选框。"""
from __future__ import annotations

from typing import Callable

from PySide6 import QtCore, QtGui, QtWidgets

from . import theme


# ---------------------------------------------------------------- confirm / prompt

def confirm(parent, text: str, title: str = "请确认", ok: str = "确定", cancel: str = "取消") -> bool:
    """The page's `confirm()`: 确定 / 取消, multi-line text kept as written."""
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Question, title, text,
                                QtWidgets.QMessageBox.StandardButton.Yes
                                | QtWidgets.QMessageBox.StandardButton.No, parent)
    box.button(QtWidgets.QMessageBox.StandardButton.Yes).setText(ok)
    box.button(QtWidgets.QMessageBox.StandardButton.No).setText(cancel)
    box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
    return box.exec() == QtWidgets.QMessageBox.StandardButton.Yes


def confirm_with_option(parent, text: str, option: str, action: str) -> bool | None:
    box = QtWidgets.QMessageBox(QtWidgets.QMessageBox.Icon.Warning, "请确认", text,
                                QtWidgets.QMessageBox.StandardButton.Ok
                                | QtWidgets.QMessageBox.StandardButton.Cancel, parent)
    box.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    box.button(QtWidgets.QMessageBox.StandardButton.Ok).setText(action)
    box.button(QtWidgets.QMessageBox.StandardButton.Cancel).setText("取消")
    box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.Cancel)
    box.setEscapeButton(QtWidgets.QMessageBox.StandardButton.Cancel)
    extra = QtWidgets.QCheckBox(option)
    box.setCheckBox(extra)
    if box.exec() != QtWidgets.QMessageBox.StandardButton.Ok:
        return None
    return extra.isChecked()


def prompt(parent, label: str, text: str = "", title: str = "请输入") -> str | None:
    """The page's `prompt()`: None when cancelled, the typed text otherwise (may be "")."""
    dlg = QtWidgets.QInputDialog(parent)
    dlg.setWindowTitle(title)
    dlg.setLabelText(label)
    dlg.setTextValue(text)
    dlg.setInputMode(QtWidgets.QInputDialog.InputMode.TextInput)
    dlg.setMinimumSize(600, dlg.sizeHint().height())      # the default is too narrow for the hints
    if dlg.exec() != QtWidgets.QDialog.DialogCode.Accepted:
        return None
    return dlg.text()


def text_dialog(parent, title: str, text: str, tip: str = "", copy: Callable[[], None] | None = None) -> None:
    """A read-only text window (citations: the page opened a new tab with a <pre>)."""
    dlg = QtWidgets.QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(680, 360)
    box = QtWidgets.QVBoxLayout(dlg)
    if tip:
        box.addWidget(theme.label(tip, "hint", wrap=True))
    body = QtWidgets.QPlainTextEdit()
    body.setPlainText(text)
    body.setReadOnly(True)
    font = QtGui.QFont("Consolas")
    font.setStyleHint(QtGui.QFont.StyleHint.Monospace)
    font.setPointSize(10)
    body.setFont(font)
    box.addWidget(body, 1)
    row = QtWidgets.QHBoxLayout()
    row.addStretch(1)
    if copy is not None:
        row.addWidget(theme.button("复制到剪贴板", "primary", slot=copy))
    row.addWidget(theme.button("关闭", slot=dlg.accept))
    box.addLayout(row)
    dlg.setModal(True)
    dlg.show()


# ---------------------------------------------------------------- toast

def toast(main, msg: str, is_err: bool = False) -> None:
    """A notice at the bottom of whichever of our windows is active (4 s, errors 8 s) -
    the page's toast(): it shows over an open dialog too."""
    win = QtWidgets.QApplication.activeWindow() or main
    lbl = QtWidgets.QLabel(msg, win)
    lbl.setObjectName("toast-err" if is_err else "toast")
    lbl.setWordWrap(True)
    lbl.setMaximumWidth(520)
    lbl.adjustSize()
    if lbl.width() > 520:
        lbl.setFixedWidth(520)
        lbl.adjustSize()
    live = getattr(win, "_lithub_toasts", None)
    if live is None:
        live = win._lithub_toasts = []           # type: ignore[attr-defined]
    stacked = sum(t.height() + 8 for t in live if t.isVisible())
    lbl.move(max(8, win.width() - lbl.width() - 16), max(8, win.height() - lbl.height() - 16 - stacked))
    live.append(lbl)
    lbl.destroyed.connect(lambda *_: live.remove(lbl) if lbl in live else None)
    lbl.show()
    lbl.raise_()
    QtCore.QTimer.singleShot(8000 if is_err else 4000, lbl.deleteLater)


# ---------------------------------------------------------------- toggle switch

class Toggle(QtWidgets.QAbstractButton):
    """The on/off switch of the settings window (「开 / 关」)."""

    def __init__(self) -> None:
        super().__init__()
        self.setCheckable(True)
        self.setFixedSize(38, 20)
        self.setCursor(QtCore.Qt.CursorShape.PointingHandCursor)

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(38, 20)

    def paintEvent(self, _event) -> None:
        on = self.isChecked()
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        painter.setPen(QtCore.Qt.PenStyle.NoPen)
        painter.setBrush(QtGui.QColor(theme.ACCENT if on else "#cbd5e1"))
        painter.drawRoundedRect(QtCore.QRectF(0.5, 0.5, 37, 19), 9.5, 9.5)
        painter.setBrush(QtGui.QColor("white"))
        painter.drawEllipse(QtCore.QRectF(19.5 if on else 1.5, 1.5, 17, 17))
        painter.end()


# ---------------------------------------------------------------- table header with a check box

class CheckHeader(QtWidgets.QHeaderView):
    """Column 0's header is a check box: tick everything / untick everything."""

    toggled = QtCore.Signal(bool)

    def __init__(self, orientation, parent=None) -> None:
        super().__init__(orientation, parent)
        self._checked = False
        self._pressed = False

    def set_checked(self, checked: bool) -> None:
        if self._checked != checked:
            self._checked = checked
            self.updateSection(0)

    def paintSection(self, painter: QtGui.QPainter, rect: QtCore.QRect, logicalIndex: int) -> None:
        super().paintSection(painter, rect, logicalIndex)
        if logicalIndex != 0:
            return
        opt = QtWidgets.QStyleOptionButton()
        style = self.style()
        w = style.pixelMetric(QtWidgets.QStyle.PixelMetric.PM_IndicatorWidth, opt, self)
        h = style.pixelMetric(QtWidgets.QStyle.PixelMetric.PM_IndicatorHeight, opt, self)
        opt.rect = QtCore.QRect(rect.x() + (rect.width() - w) // 2, rect.y() + (rect.height() - h) // 2, w, h)
        state = QtWidgets.QStyle.StateFlag.State_Enabled
        state |= (QtWidgets.QStyle.StateFlag.State_On if self._checked
                  else QtWidgets.QStyle.StateFlag.State_Off)
        if self._pressed:
            state |= QtWidgets.QStyle.StateFlag.State_Sunken
        opt.state = state
        style.drawPrimitive(QtWidgets.QStyle.PrimitiveElement.PE_IndicatorCheckBox, opt, painter, self)

    def mousePressEvent(self, event: QtGui.QMouseEvent) -> None:
        if self.logicalIndexAt(event.position().toPoint()) == 0:
            self._pressed = True
            self._checked = not self._checked
            self.updateSection(0)
            self.toggled.emit(self._checked)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        self._pressed = False
        self.updateSection(0)
        super().mouseReleaseEvent(event)


def hline() -> QtWidgets.QFrame:
    line = QtWidgets.QFrame()
    line.setFrameShape(QtWidgets.QFrame.Shape.HLine)
    line.setStyleSheet(f"color:{theme.LINE};")
    return line
