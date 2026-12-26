"""配色与样式表:app 窗口的配色与控件样式。"""
from __future__ import annotations

import html

from PySide6 import QtCore, QtGui, QtWidgets


def escape(text) -> str:
    """For the rich-text lists (progress, CDP panel): the page's esc()."""
    return html.escape(str(text))

BG, PANEL, LINE, INK, SUB, ACCENT = "#f2f5f6", "#ffffff", "#dce4e9", "#142b3a", "#52697a", "#096b62"
OK, BAD, WARN, CHAIN_BG = "#16a34a", "#dc2626", "#b45309", "#eef2ff"

STYLE = f"""
QWidget {{ color: {INK}; font-size: 13px; }}
QMainWindow, QDialog {{ background: #ffffff; }}
QFrame#toolbar {{ background: #ffffff; border-bottom: 1px solid {LINE}; }}
QLabel#brand {{ font-size: 19px; color: {INK}; font-weight: 700; }}
QLabel#brand-icon {{ background: {ACCENT}; color: white; border-radius: 7px; font-size: 21px; font-weight: 700; }}
QScrollArea#literature-detail, QWidget#detail-body {{ background: #ffffff; }}
QTabWidget::tab-bar {{ left: 0; }}
QLabel#section-heading {{ font-size: 15px; font-weight: 700; }}
QLabel#body-text {{ color: {SUB}; padding: 5px 0; font-size: 14px; }}
QLabel#attachment-type {{ background: #eef3f5; color: {ACCENT}; border-radius: 6px; font-weight: 700; }}
QPushButton#attachment {{ text-align: left; border: none; background: transparent; font-weight: 600; }}
QPushButton#attachment:hover {{ background: #eef8f6; }}
QLabel#list-footer {{ padding: 8px 18px; color: {SUB}; border-top: 1px solid {LINE}; }}
QLineEdit#global-search {{ background: #f2f5f6; }}
QTableView#library-table {{ border-radius: 0; border-left: 0; border-right: 0; }}
QTabWidget::pane {{ border: none; border-top: 1px solid {LINE}; }}
QTabBar::tab {{ padding: 9px 11px; color: {SUB}; background: white; border: none; }}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom: 2px solid {ACCENT}; font-weight: 700; }}
QWidget#sidebar {{ background: #eef4f5; border-right: 1px solid #dce4e9; }}
QWidget#sidebar QScrollArea, QWidget#sidebar-body {{ background: #f2f5f6; }}
QLineEdit, QPlainTextEdit, QTextEdit, QTextBrowser, QComboBox, QSpinBox, QDoubleSpinBox {{
    border: 1px solid #d6e0e7; border-radius: 8px; padding: 7px 9px; background: #ffffff;
    selection-background-color: {ACCENT}; }}
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus {{
    border-color: {ACCENT}; }}
QComboBox::drop-down {{ border: none; width: 20px; }}
QComboBox QAbstractItemView {{ selection-background-color: {ACCENT}; }}
QPushButton {{ border: 1px solid #d6e0e7; border-radius: 8px; padding: 7px 13px; background: #ffffff; }}
QPushButton:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
QPushButton:pressed {{ background: #e9f6f3; }}
QPushButton:disabled {{ color: #aab5be; border-color: #e0e7ec; background: #f3f6f8; }}
QPushButton[property="primary"] {{ background: #087f73; color: white; border-color: #087f73; font-weight: 600; }}
QPushButton[property="primary"]:hover {{ background: #06695f; color: white; }}
QPushButton[property="primary"]:disabled {{ background: #9dc9c2; border-color: #9dc9c2; color: white; }}
QPushButton[property="warning"] {{ background: #fff2de; color: {WARN}; border-color: #fff2de; font-weight: 600; }}
QPushButton[property="danger"] {{ background: {BAD}; color: white; border-color: {BAD}; font-weight: 600; }}
QPushButton[property="danger"]:hover {{ background: #b91c1c; color: white; }}
QPushButton[property="muted"] {{ background: #8b98a5; color: white; border-color: #8b98a5; }}
QToolButton {{ border: 1px solid #d6e0e7; border-radius: 7px; padding: 5px 9px; background: #ffffff; }}
QToolButton:hover {{ border-color: {ACCENT}; color: {ACCENT}; }}
QHeaderView::section {{ background: #f3f6f8; color: {SUB}; border: none; border-bottom: 1px solid #dce4e9; padding: 7px 8px; font-weight: 600; }}
QTreeView, QTableView, QListWidget {{ background: #ffffff; border: 1px solid #dce4e9; border-radius: 8px; }}
QTreeView::item, QTableView::item {{ padding: 7px 8px; border: none; }}
QTreeView::item:selected, QTableView::item:selected, QListWidget::item:selected {{ background: #dff2ee; color: #075e56; }}
QTreeView::item:hover, QTableView::item:hover {{ background: #eff8f6; }}
QProgressBar {{ border: 1px solid #d6e0e7; border-radius: 7px; background: #eef2f4; height: 12px; }}
QProgressBar::chunk {{ background: #087f73; border-radius: 6px; }}
QSplitter::handle {{ background: #dce4e9; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{ background: #c3d0d7; border-radius: 5px; min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: #9fb1bb; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 0; }}
QScrollBar::handle:horizontal {{ background: #c3d0d7; border-radius: 5px; min-width: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QDockWidget::title {{ background: #eef3f5; padding: 7px 9px; }}
QStatusBar {{ color: {SUB}; }}
QLabel#hint {{ color: {SUB}; }}
QLabel#muted {{ color: #aab5be; }}
QLabel#chip {{ background: #e5f4f1; color: #087f73; border-radius: 10px; padding: 4px 10px; }}
QLabel#note {{ color: {WARN}; font-size: 12px; }}
QFrame#bar {{ background: #eef8f6; border-bottom: 1px solid #d6e8e4; }}
QFrame#card {{ background: #ffffff; border: 1px solid #dce4e9; border-radius: 10px; }}
QFrame#warnbox {{ background: #fff7ed; border: 1px solid #fed7aa; border-radius: 8px; }}
QFrame#errbox {{ background: #fee2e2; border: 1px solid #fecaca; border-radius: 8px; }}
QLabel#toast {{ background: #162b35; color: white; border-radius: 8px; padding: 10px 14px; }}
QLabel#toast-err {{ background: #991b1b; color: white; border-radius: 8px; padding: 10px 14px; }}
QLabel#tag {{ color: #516675; background: #eef3f5; border: 1px solid #d6e0e7; border-radius: 10px; padding: 2px 8px; }}
QLabel#tag-default {{ color: #087f73; background: #e5f4f1; border: 1px solid #bde2db; border-radius: 10px; padding: 2px 8px; }}
QLabel#title {{ font-size: 19px; font-weight: 700; color: #142b3a; }}
QLabel#group-title {{ color: {SUB}; font-weight: 600; font-size: 12px; }}
QLabel#abstract {{ background: #ffffff; border: 1px solid #dce4e9; border-radius: 8px; padding: 10px; }}
QPushButton#nav {{ border: none; text-align: left; padding: 9px 11px; border-radius: 8px; background: transparent; }}
QPushButton#nav:hover {{ background: #e5f4f1; color: #087f73; }}
QPushButton#nav:checked {{ background: #d9efeb; color: #087f73; font-weight: 700; }}
QPushButton#link {{ border: none; background: transparent; color: {ACCENT}; padding: 1px 3px; text-align: left; }}
QToolButton#rowact {{ border: 1px solid #dce4e9; background: #ffffff; border-radius: 6px; padding: 2px 6px; color: {SUB}; }}
QToolButton#rowact:hover {{ border-color: #087f73; color: #087f73; }}

/* Desktop navigation and work area */
QFrame#toolbar {{ border-bottom: 1px solid #dfe6ec; background: #ffffff; }}
QLabel#brand {{ font-size: 19px; color: #102c3c; font-weight: 700; }}
QLabel#brand-icon {{ background: #087f74; border-radius: 9px; }}
QLineEdit#global-search {{ padding: 9px 12px; border: 1px solid #e1e9ef; border-radius: 9px; background: #f3f6f9; }}
QLineEdit#global-search:focus {{ background: white; border-color: #13897f; }}
QWidget#sidebar, QWidget#sidebar QScrollArea, QWidget#sidebar-body {{ background: #142e40; border: none; }}
QFrame#sidebar-tools {{ background: #142e40; border-top: 1px solid #2b4556; }}
QWidget#sidebar QPushButton#nav {{ color: #dfebf0; padding: 11px 9px; border: none; border-radius: 7px; font-size: 14px; background: transparent; }}
QWidget#sidebar QPushButton#nav:hover, QWidget#sidebar QPushButton#nav:focus {{ background: #233f52; color: white; }}
QWidget#sidebar QPushButton#nav:checked {{ background: #12675f; color: #ffffff; font-weight: 600; }}
QWidget#sidebar QLabel#group-title {{ color: #9bb6c6; font-size: 12px; padding: 3px 9px 6px; }}
QWidget#sidebar QLabel#hint {{ color: #bbced9; font-size: 12px; padding-right: 2px; }}
QWidget#sidebar QLabel#muted {{ color: #92adbf; padding: 6px 10px; }}
QWidget#sidebar QToolButton {{ border: none; background: transparent; padding: 5px; color: #d3e2ea; }}
QWidget#sidebar QToolButton:hover, QWidget#sidebar QToolButton:focus {{ background: #305164; }}
QWidget#sidebar QToolButton::menu-indicator {{ image: none; }}
QWidget#sidebar QScrollBar::handle:vertical {{ background: #456174; }}
QWidget#sidebar QScrollBar:vertical {{ background: #142e40; width: 6px; }}
QMenu {{ background: white; border: 1px solid #d6e2e9; padding: 5px; color: #1b3446; }}
QMenu::item {{ border-radius: 5px; padding: 7px 26px 7px 12px; }}
QMenu::item:selected {{ background: #e4f5f1; color: #09675d; }}
QMenu::item:disabled {{ color: #98a7b4; }}
QMenu::separator {{ height: 1px; background: #e3ebef; margin: 5px 6px; }}
QFrame#toolbar QPushButton {{ min-height: 20px; }}
QPushButton#chrome, QToolButton#chrome {{ background: transparent; border: 1px solid transparent; color: #445e73; padding: 7px; border-radius: 7px; }}
QPushButton#chrome:hover, QPushButton#chrome:focus, QToolButton#chrome:hover, QToolButton#chrome:focus {{ border-color: #d5e1e9; background: #f0f5f7; }}
QPushButton#chrome:checked {{ background: #e3f3f0; border-color: #b7dfd8; }}
QSplitter#workspace::handle {{ background: #e1e8ec; }}
QSplitter#workspace::handle:hover {{ background: #60b5a7; }}
QFrame#bulk {{ background: #e7f6f2; border-bottom: 1px solid #bedfd7; }}
QFrame#bulk QPushButton {{ padding: 7px 10px; }}
QPushButton#remove-items {{ color: #ac313b; border-color: #ebcdd2; }}
QPushButton#remove-items:hover {{ background: #fff0f1; }}
QTableView#library-table {{ border: none; border-top: 1px solid #e4ebef; background: white; outline: none; }}
QTableView#library-table:focus {{ border-top-color: #79bcb2; }}
QLabel#result-count {{ color: #087568; background: #e4f4f0; font-size: 12px; font-weight: 600; padding: 3px 8px; border-radius: 8px; }}
QLabel#detail-heading {{ font-size: 12px; font-weight: 600; color: #637f90; }}
QLabel#title {{ font-size: 19px; color: #122f42; font-weight: 700; }}
QLabel#body-text {{ color: #354f60; font-size: 14px; padding: 3px 0; }}
QFrame#attachment-row {{ background: #f5f8fa; border: 1px solid #e2ebef; border-radius: 8px; }}
QLabel#attachment-type {{ color: #106f67; background: #e2f2ed; font-size: 12px; font-weight: 700; border-radius: 5px; }}
QLabel#pdf-badge {{ color: #ab4337; background: #fbe8e5; font-size: 12px; font-weight: 700; border-radius: 5px; }}
QToolButton#tag {{ color: #1e635e; background: #edf7f4; border: 1px solid #d4eae5; padding: 4px 9px; }}
QToolButton#tag:hover {{ color: #9d3727; border-color: #efc9c1; }}
QLabel#shortcut-key {{ border: 1px solid #d7e3e9; color: #416074; border-radius: 5px; background: #f5f8fa; font-size: 12px; padding: 4px 8px; }}
QTabWidget#paper-tabs QTabBar::tab {{ padding: 10px 8px; }}
QStatusBar {{ background: #f6f9fb; border-top: 1px solid #dfe8ed; padding: 0 8px; }}
QStatusBar::item {{ border: none; }}
QPushButton#library-location {{ color: #445e70; background: transparent; border: none; padding: 3px 7px; font-size: 12px; }}
QPushButton#library-location:hover {{ background: #e1eeef; color: #096b62; }}
QLabel#connection {{ font-size: 12px; color: #486377; }}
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
    lbl.setTextFormat(QtCore.Qt.TextFormat.PlainText)
    lbl.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
    return lbl
