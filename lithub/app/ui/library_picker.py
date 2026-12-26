"""Nonblocking read-only discovery for the desktop library chooser."""
from __future__ import annotations

from datetime import datetime
from threading import Event

from PySide6 import QtCore as C, QtWidgets as W

from ...core import catalog
from . import workers


def _label(text, name):
    label = W.QLabel()
    label.setTextFormat(C.Qt.TextFormat.PlainText)
    label.setText(text)
    label.setObjectName(name)
    label.setAttribute(C.Qt.WidgetAttribute.WA_TransparentForMouseEvents)
    return label


def _date(row):
    opened = row["last_opened"]
    value = datetime.fromisoformat(opened or row["modified"]).astimezone()
    return ("最近使用  " if opened else "上次使用未知   ·   文件修改  ") + value.strftime("%Y-%m-%d %H:%M")


class LibraryRow(W.QPushButton):
    """The whole row is one keyboard-accessible target."""
    def __init__(self, row, activate):
        super().__init__()
        self.row = row
        self.setObjectName("libraryRow")
        self.setProperty("recent", row["selected"])
        self.setAutoDefault(False)
        self.setCursor(C.Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(W.QSizePolicy.Policy.Expanding, W.QSizePolicy.Policy.Fixed)
        box = W.QGridLayout(self)
        box.setContentsMargins(16, 11, 15, 12)
        box.setVerticalSpacing(5)
        box.setColumnStretch(0, 1)
        top = W.QHBoxLayout()
        top.setSpacing(9)
        self.title = _label("", "libraryName")
        self.title.setMinimumWidth(48)
        self.title.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Preferred)
        top.addWidget(self.title, 1)
        top.addWidget(_label(f"{row['papers']:,} 篇", "paperCount"))
        if row["selected"]:
            top.addWidget(_label("当前选择", "selectedLibrary"))
        if row["legacy"]:
            top.addWidget(_label("旧版", "oldLibrary"))
        box.addLayout(top, 0, 0)
        self.path = _label("", "libraryPath")
        self.path.setSizePolicy(W.QSizePolicy.Policy.Ignored, W.QSizePolicy.Policy.Preferred)
        box.addWidget(self.path, 1, 0, 1, 2)
        box.addWidget(_label(_date(row), "libraryDate"), 2, 0, 1, 2)
        action = "创建升级副本  ›" if row["legacy"] else "打开  ›"
        box.addWidget(_label(action, "libraryOpen"), 0, 1, C.Qt.AlignmentFlag.AlignRight)
        self.setAccessibleName(f"{row['name']}，{row['papers']} 篇，{row['root']}，{_date(row)}，{action}")
        self.setToolTip(row["root"])
        self.clicked.connect(lambda: activate(row))

    def sizeHint(self):
        if self.layout() is None:
            return super().sizeHint()
        return C.QSize(360, self.layout().sizeHint().height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        for label, key in ((self.title, "name"), (self.path, "root")):
            label.setText(label.fontMetrics().elidedText(
                self.row[key], C.Qt.TextElideMode.ElideMiddle, label.width()))


class LibraryPicker(W.QWidget):
    def __init__(self, activate, manual):
        super().__init__()
        self.activate = activate
        self.tasks = workers.Tasks()
        self.stop = Event()
        self.rows = []
        self.setStyleSheet("""
            QPushButton#libraryRow {background: white; border:1px solid #dce5ea; border-radius:9px; padding:0}
            QPushButton#libraryRow[recent=true] {background:#f0fbf8; border-color:#90cfc2}
            QPushButton#libraryRow:hover, QPushButton#libraryRow:focus {background:#e3f6f1; border-color:#138478}
            QLabel#libraryName {font-size:16px; font-weight:700; color:#13354a}
            QLabel#libraryPath {font-size:13px; color:#385568}
            QLabel#libraryDate {font-size:12px; color:#5c7181}
            QLabel#paperCount, QLabel#selectedLibrary, QLabel#oldLibrary {
                font-size:12px; font-weight:600; border-radius:4px; padding:3px 7px; background:#ebf1f7}
            QLabel#selectedLibrary {background:#d5f1e9; color:#076b60}
            QLabel#oldLibrary {background:#fff1db; color:#965006}
            QLabel#libraryOpen {font-weight:600; color:#00766b; padding-left:16px}
            QScrollArea, QWidget#cards {background:white;border:none}
        """)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        bar = W.QHBoxLayout()
        self.summary = _label("正在查找本机文献库…", "muted")
        bar.addWidget(self.summary, 1)
        self.refresh = W.QPushButton("重新查找")
        self.refresh.clicked.connect(self.scan)
        self.manual = W.QPushButton("选择其他目录…")
        self.manual.clicked.connect(manual)
        for button in (self.refresh, self.manual):
            button.setAutoDefault(False)
            bar.addWidget(button)
        layout.addLayout(bar)
        self.area = W.QScrollArea()
        self.area.setWidgetResizable(True)
        self.area.setMinimumHeight(240)
        layout.addWidget(self.area, 1)

    def cancel(self):
        self.stop.set()

    def scan(self):
        self.cancel()
        self.stop = token = Event()
        self.refresh.setEnabled(False)
        self.summary.setText("正在查找本机文献库…")
        self.rows = []
        cards = W.QWidget()
        cards.setObjectName("cards")
        self.box = W.QVBoxLayout(cards)
        self.box.setContentsMargins(1, 5, 6, 4)
        self.box.setSpacing(9)
        self.box.setSizeConstraint(W.QLayout.SizeConstraint.SetMinAndMaxSize)
        self.box.addStretch()
        self.area.setWidget(cards)

        def add(row):
            if token.is_set():
                return
            index = sum(catalog.sort_key(item.row) <= catalog.sort_key(row) for item in self.rows)
            button = LibraryRow(row, self.activate)
            self.rows.insert(index, button)
            self.box.insertWidget(index, button)
            button.ensurePolished()
            button.setMinimumHeight(button.sizeHint().height())
            self.summary.setText(f"已发现 {len(self.rows)} 个库，继续查找中…")

        def finish(error=None):
            if token.is_set():
                return
            self.refresh.setEnabled(True)
            message = f"找到 {len(self.rows)} 个文献库" if not error else "查找中断，请重试"
            self.summary.setText(message)
            if not self.rows:
                self.box.insertWidget(0, _label("未发现可用文献库", "libraryName"))
                self.box.insertWidget(1, _label("可选择包含 data 文件夹的目录，或在左侧新建文献库。", "muted"))

        self.tasks.start("查找本机文献库", lambda: catalog.discover(
            stopped=token.is_set, on_found=lambda row: workers.ui_post(add, row)),
            done=lambda _: finish(), fail=finish)
