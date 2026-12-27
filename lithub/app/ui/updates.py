"""Explicit release browsing and background verification, with no auto-install."""
from pathlib import Path

from PySide6 import QtCore as C, QtGui as G, QtWidgets as W

from ...services.updates import RELEASES_URL, verify_installer
from ...versions import version_info
from . import theme, workers


class UpdateDialog(W.QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("版本与更新 · LiteratureHub")
        self.resize(626, 470)
        self.pool = workers.Tasks()
        self._closed = False
        self.finished.connect(self._finish)
        root = W.QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 18)
        root.setSpacing(13)
        info = version_info()
        header = W.QHBoxLayout()
        header.addWidget(theme.label(f"LiteratureHub   {info['product']}", "title"))
        header.addStretch()
        header.addWidget(theme.button("查看 GitHub 发布页", slot=self.browse))
        root.addLayout(header)
        root.addWidget(theme.label(
            f"数据库格式 {info['schema']}     配置格式 {info['config']}     API v{info['api']}", "hint"))
        root.addWidget(theme.label(
            "本版支持中文智能分组、PDF 选摘与阅读进度。AI 可通过本地 MCP 读取原文页和批注。", wrap=True))
        card = W.QFrame()
        card.setObjectName("card")
        box = W.QVBoxLayout(card)
        box.setContentsMargins(16, 14, 16, 16)
        box.setSpacing(10)
        row = W.QHBoxLayout()
        self.title = theme.label("核对安装包", "section-heading")
        row.addWidget(self.title, 1)
        self.pick = theme.button("选择安装包…", "primary", slot=self.select)
        row.addWidget(self.pick)
        box.addLayout(row)
        self.summary = theme.label(
            "下载同一版本的安装包和 SHA256SUMS，放到同一文件夹。校验在本机完成，不会运行安装包。",
            "body-text", wrap=True)
        box.addWidget(self.summary)
        self.digest = theme.label("", "hint", wrap=True)
        self.digest.hide()
        box.addWidget(self.digest)
        root.addWidget(card)
        root.addWidget(theme.label("升级与回退", "section-heading"))
        root.addWidget(theme.label(
            "先在「库管理」备份文献库，退出程序后再安装。覆盖安装会保留库选择和本机配置。"
            "需要回退时请保留新版库，用旧版在空目录恢复升级前的备份。",
            "body-text", wrap=True))
        root.addStretch()
        row = W.QHBoxLayout()
        row.addWidget(theme.label("校验值只能核对文件内容，请确认下载来源可信。", "hint", wrap=True), 1)
        row.addWidget(theme.button("关闭", slot=self.reject))
        root.addLayout(row)

    def _finish(self, _result):
        self._closed = True

    def browse(self):
        if not G.QDesktopServices.openUrl(C.QUrl(RELEASES_URL)):
            W.QMessageBox.information(self, "请在浏览器打开", RELEASES_URL)

    def select(self):
        path, _ = W.QFileDialog.getOpenFileName(
            self, "选择安装包", "", "LiteratureHub 安装包 (LiteratureHub-Setup-*.exe)")
        if not path:
            return
        self.pick.setEnabled(False)
        self.title.setText("正在校验…")
        self.summary.setText(Path(path).name)
        self.digest.hide()
        self.pool.start("校验安装包", verify_installer, Path(path),
                        done=self._verified, fail=self._error)

    def _error(self, error):
        if not self._closed:
            self.title.setText("未通过校验")
            self.summary.setText(str(error))
            self.pick.setEnabled(True)

    def _verified(self, report):
        if self._closed:
            return
        state = report["state"]
        label = {"upgrade": "较新版本", "same": "与当前版本相同", "downgrade": "较旧版本"}[state]
        self.title.setText(f"{label}   {report['version']}")
        advice = {"upgrade": "请先备份并退出，再打开安装包。",
                  "same": "无需升级。",
                  "downgrade": "请勿直接降级打开新版库。"}[state]
        self.summary.setText(f"校验通过，文件大小 {report['bytes'] / 1048576:.1f} MB。{advice}")
        self.digest.setText("SHA-256  " + report["sha256"])
        self.digest.show()
        self.pick.setEnabled(True)
