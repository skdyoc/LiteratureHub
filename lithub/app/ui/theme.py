"""配色与样式表:沿用浏览器页面(style.css)的那一套变量,让两种界面看起来是同一个程序。"""
from __future__ import annotations

import html

from PySide6 import QtCore, QtGui, QtWidgets


def escape(text) -> str:
    """For the rich-text lists (progress, CDP panel): the page's esc()."""
    return html.escape(str(text))

BG, PANEL, LINE, INK, SUB, ACCENT = "#f5f6f8", "#ffffff", "#e2e5ea", "#1f2430", "#6b7280", "#2563eb"
OK, BAD, WARN, CHAIN_BG = "#16a34a", "#dc2626", "#b45309", "#eef2ff"

STYLE = f"""
QWidget {{ color: {INK}; font-size: 13px; }}
QMainWindow, QDialog {{ background: {BG}; }}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QDoubleSpinBox {{
    border: 1px solid {LINE}; border-radius: 5px; padding: 4px 6px; background: {PANEL};
    selection-background-color: {ACCENT}; }}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{ selection-background-color: {ACCENT}; }}
QPushButton {{ border: 1px solid #d7dbe2; border-radius: 6px; padding: 5px 11px; background: {PANEL}; }}
QPushButton:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
QPushButton:pressed {{ background: {CHAIN_BG}; }}
QPushButton:disabled {{ color: #b6bcc6; border-color: {LINE}; background: #f6f7f9; }}
QPushButton[property="primary"] {{ background: {ACCENT}; color: white; border-color: {ACCENT}; }}
QPushButton[property="primary"]:hover {{ background: #1d4ed8; color: white; }}
QPushButton[property="primary"]:disabled {{ background: #b7c6f5; border-color: #b7c6f5; color: white; }}
QPushButton[property="danger"] {{ background: {BAD}; color: white; border-color: {BAD}; font-weight: 600; }}
QPushButton[property="danger"]:hover {{ background: #b91c1c; color: white; }}
QPushButton[property="muted"] {{ background: #9ca3af; color: white; border-color: #9ca3af; }}
QPushButton[property="muted"]:hover {{ background: #6b7280; color: white; }}
QToolButton {{ border: 1px solid #d7dbe2; border-radius: 5px; padding: 3px 8px; background: {PANEL}; }}
QToolButton:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
QToolButton:disabled {{ color: #b6bcc6; }}
QHeaderView::section {{ background: #f3f4f6; color: {SUB}; border: none;
    border-bottom: 1px solid {LINE}; border-right: 1px solid {LINE}; padding: 5px 6px; font-weight: 600; }}
QTreeView, QTableView, QListWidget {{ background: {PANEL}; border: 1px solid {LINE}; }}
QTreeView::item, QTableView::item {{ padding: 3px 5px; border: none; }}
QTreeView::item:selected, QTableView::item:selected, QListWidget::item:selected {{
    background: {CHAIN_BG}; color: {ACCENT}; }}
QTreeView::item:hover, QTableView::item:hover {{ background: #f3f6ff; }}
QTreeView::branch {{ background: {PANEL}; }}
QProgressBar {{ border: 1px solid {LINE}; border-radius: 6px; background: #e5e7eb; height: 12px; }}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 5px; }}
QSplitter::handle {{ background: {LINE}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #cfd4dc; border-radius: 5px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: #b6bcc6; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #cfd4dc; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: none; }}
QDockWidget {{ color: {INK}; titlebar-close-icon: none; titlebar-normal-icon: none; }}
QDockWidget::title {{ background: #e9edf3; padding: 5px 8px; }}
QStatusBar {{ color: {SUB}; }}
QLabel#hint {{ color: {SUB}; }}
QLabel#muted {{ color: #aab0bb; }}
QLabel#chip {{ background: #eef2ff; color: {ACCENT}; border-radius: 9px; padding: 3px 10px; }}
QLabel#stat {{ color: {SUB}; }}
QLabel#note {{ color: {WARN}; font-size: 12px; }}
QFrame#bar {{ background: {CHAIN_BG}; border-bottom: 1px solid {LINE}; }}
QFrame#card {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 6px; }}
QFrame#warnbox {{ background: #fff7ed; border: 1px solid #fed7aa; border-radius: 4px; }}
QFrame#errbox {{ background: #fee2e2; border: 1px solid #fecaca; border-radius: 4px; }}
QFrame#banner {{ background: {BAD}; color: white; }}
QLabel#banner {{ background: {BAD}; color: white; padding: 8px 12px; font-size: 13px; }}
QLabel#toast {{ background: #1f2937; color: white; border-radius: 6px; padding: 9px 14px; }}
QLabel#toast-err {{ background: #991b1b; color: white; border-radius: 6px; padding: 9px 14px; }}
QLabel#tag {{ color: {SUB}; background: #f3f4f6; border: 1px solid {LINE}; border-radius: 9px; padding: 1px 7px; }}
QLabel#tag-default {{ color: {ACCENT}; background: {CHAIN_BG}; border: 1px solid #c7d2fe; border-radius: 9px; padding: 1px 7px; }}
QLabel#tag-explicit {{ color: {WARN}; background: #fff7ed; border: 1px solid #fed7aa; border-radius: 9px; padding: 1px 7px; }}
QLabel#tag-pending {{ color: white; background: {ACCENT}; border-radius: 9px; padding: 1px 7px; }}
QLabel#tag-restart {{ color: #6d28d9; background: #f5f3ff; border: 1px solid #ddd6fe; border-radius: 9px; padding: 1px 7px; }}
QLabel#title {{ font-size: 17px; font-weight: 600; }}
QLabel#group-title {{ color: {SUB}; font-weight: 600; font-size: 12px; }}
QLabel#abstract {{ background: {PANEL}; border: 1px solid {LINE}; border-radius: 6px; padding: 8px; }}
QPushButton#nav {{ border: none; text-align: left; padding: 6px 8px; border-radius: 5px; background: transparent; }}
QPushButton#nav:hover {{ background: #f3f6ff; color: {ACCENT}; }}
QPushButton#nav:checked {{ background: {CHAIN_BG}; color: {ACCENT}; font-weight: 600; }}
QPushButton#link {{ border: none; background: transparent; color: {ACCENT}; padding: 1px 3px; text-align: left; }}
QPushButton#link:hover {{ background: #eef2ff; }}
QToolButton#rowact {{ border: 1px solid {LINE}; background: {PANEL}; border-radius: 4px; padding: 1px 5px; color: {SUB}; }}
QToolButton#rowact:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
"""


def apply(app: QtWidgets.QApplication) -> None:
    """Fusion + the page's palette: the same look whatever the Windows theme does."""
    app.setStyle("Fusion")
    font = QtGui.QFont("Microsoft YaHei UI" if _has("Microsoft YaHei UI") else app.font().family())
    font.setPointSize(9)
    app.setFont(font)
    app.setStyleSheet(STYLE)


def _has(family: str) -> bool:
    return family in QtGui.QFontDatabase.families()


def set_prop(widget, value: str) -> None:
    """QPushButton[property="primary"] styling: the selector reads an attribute called
    ``property`` - its VALUE is the kind (primary / danger / muted)."""
    widget.setProperty("property", value)
    widget.style().unpolish(widget)
    widget.style().polish(widget)


def button(text: str, prop: str = "", tip: str = "", slot=None) -> QtWidgets.QPushButton:
    b = QtWidgets.QPushButton(text)
    if prop:
        set_prop(b, prop)
    if tip:
        b.setToolTip(tip)
    if slot is not None:
        b.clicked.connect(lambda *_: slot())
    return b


def nav_button(text: str, tip: str = "", slot=None) -> QtWidgets.QPushButton:
    """A row of the left navigation. A push button, not a tool button: only this one honours
    ``text-align: left`` in a style sheet, and a nav row is as wide as the pane."""
    b = QtWidgets.QPushButton(text)
    b.setObjectName("nav")
    b.style().unpolish(b)
    b.style().polish(b)
    if tip:
        b.setToolTip(tip)
    if slot is not None:
        b.clicked.connect(lambda *_: slot())
    return b


def tool_button(text: str, tip: str = "", slot=None, object_name: str = "") -> QtWidgets.QToolButton:
    b = QtWidgets.QToolButton(text=text)
    if tip:
        b.setToolTip(tip)
    if object_name:
        b.setObjectName(object_name)
        b.style().unpolish(b)             # a #name selector only takes effect after a re-polish
        b.style().polish(b)
    if slot is not None:
        b.clicked.connect(lambda *_: slot())
    return b


def tag(text: str, kind: str = "", tip: str = "") -> QtWidgets.QLabel:
    """A small label chip (默认 … / 链路 / 来历 / 已修改 / 需重启 / 未应用)."""
    lbl = QtWidgets.QLabel(text)
    lbl.setObjectName(f"tag-{kind}" if kind else "tag")
    if tip:
        lbl.setToolTip(tip)
    return lbl


class WrapLabel(QtWidgets.QLabel):
    """A word-wrapped label that never dictates the width of its layout. QLabel's own minimum
    is its longest unbreakable word - a file path has no break opportunities, so one long path
    counted as a 500-pixel word and pushed the whole pane wide (horizontal scroll bar, buttons
    past the right edge). Qt still breaks a word that does not fit, so nothing gets cut."""

    def minimumSizeHint(self) -> QtCore.QSize:  # noqa: N802 (Qt name)
        size = super().minimumSizeHint()
        return QtCore.QSize(min(size.width(), 100), size.height())


def label(text: str, name: str = "", tip: str = "", wrap: bool = False) -> QtWidgets.QLabel:
    lbl = WrapLabel(text) if wrap else QtWidgets.QLabel(text)
    if name:
        lbl.setObjectName(name)
        lbl.style().unpolish(lbl)
        lbl.style().polish(lbl)
    if tip:
        lbl.setToolTip(tip)
    if wrap:
        lbl.setWordWrap(True)
    lbl.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl
