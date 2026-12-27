"""Read-only library inspection with per-attachment evidence."""
from __future__ import annotations

import json
from pathlib import Path

from PySide6 import QtCore as C, QtWidgets as W

from .. import paths
from . import theme, workers

_INTEGRITY = dict(matched="一致", changed="有变化", unchecked="未核验")
_BODY = dict(indexed="已索引", partial="部分索引", error="索引失败", stale="待更新",
             pending="等待索引", missing="无正文", legacy="旧版索引")


class QualityDialog(W.QDialog):
    locate = C.Signal(int)

    def __init__(self, api, parent=None):
        super().__init__(parent)
        self.api, self.pool = api, workers.Tasks()
        self.report = {}
        self._closed = False
        self.finished.connect(self._finish)
        self.setWindowTitle("文献库体检 · LiteratureHub")
        self.resize(1040, 650)
        self.setStyleSheet("""
            QDialog,QTreeWidget,QPlainTextEdit {background:white;color:#153143}
            QTreeWidget,QPlainTextEdit {border:1px solid #e2eaec;border-radius:6px}
            QTreeWidget::item {padding:8px 3px;border-bottom:1px solid #eef2f3}
            QTreeWidget::item:selected {background:#e6f5f0;color:#066e62}
            QHeaderView::section {background:#f6f9f9;color:#536877;padding:8px;border:none}
        """)
        root = W.QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 20)
        root.setSpacing(12)
        top = W.QHBoxLayout()
        title = W.QLabel("文献库体检")
        title.setStyleSheet("font-size:23px;font-weight:700;color:#173244")
        top.addWidget(title)
        top.addStretch()
        self.filter = W.QComboBox()
        self.filter.setAccessibleName("按体检分类筛选")
        self.filter.currentIndexChanged.connect(self._filter)
        top.addWidget(self.filter)
        self.refresh_button = theme.button("重新体检", slot=self.refresh)
        self.export_button = theme.button("导出全部明细", slot=self.export)
        top.addWidget(self.refresh_button)
        top.addWidget(self.export_button)
        root.addLayout(top)
        self.summary = W.QLabel()
        self.summary.setTextFormat(C.Qt.PlainText)
        self.summary.setWordWrap(True)
        root.addWidget(self.summary)
        self.table = W.QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setHeaderLabels(["编号", "文献", "PDF", "页数", "哈希", "正文", "检查说明"])
        self.table.header().setStretchLastSection(False)
        self.table.header().setSectionResizeMode(1, W.QHeaderView.Stretch)
        for column, width in [(0, 66), (2, 102), (3, 62), (4, 82), (5, 92), (6, 275)]:
            self.table.setColumnWidth(column, width)
        self.table.itemSelectionChanged.connect(self._details)
        self.table.itemDoubleClicked.connect(self._locate)
        root.addWidget(self.table, 1)
        self.details = W.QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumHeight(104)
        self.details.setAccessibleName("所选文献的附件明细")
        root.addWidget(self.details)
        bottom = W.QHBoxLayout()
        hint = W.QLabel("只读检查。单页专利或摘要可能完整，请结合原文确认。")
        hint.setWordWrap(True)
        bottom.addWidget(hint, 1)
        self.locate_button = theme.button("定位文献", "primary", slot=self._locate)
        bottom.addWidget(self.locate_button)
        bottom.addWidget(theme.button("关闭", slot=self.reject))
        root.addLayout(bottom)
        self.refresh()

    def _finish(self):
        self._closed = True

    def refresh(self):
        self.summary.setText("正在检查 PDF 页面、SHA-256 和正文索引…")
        self.table.clear()
        self.details.clear()
        for control in (self.filter, self.export_button, self.refresh_button, self.locate_button):
            control.setEnabled(False)
        self.pool.start("文献库体检",
                        lambda: self.api.post(paths.LIBRARY_QUALITY, {"deep": True}),
                        done=self._loaded, fail=self._failed)

    def _failed(self, error):
        if not self._closed:
            self.refresh_button.setEnabled(True)
            self.summary.setText(f"体检未完成，请重试。{error}")

    def _loaded(self, report):
        if self._closed:
            return
        self.report = report
        self.summary.setText(report["summary"])
        previous = self.filter.currentData()
        with C.QSignalBlocker(self.filter):
            self.filter.clear()
            self.filter.addItem(f"全部文献（{report['total']}）", "")
            for key, label in report["labels"].items():
                self.filter.addItem(f"{label}（{report['counts'][key]}）", key)
            self.filter.setCurrentIndex(max(0, self.filter.findData(previous)))
        self.filter.setEnabled(True)
        self.refresh_button.setEnabled(True)
        self.export_button.setEnabled(True)
        self._filter()

    def _filter(self):
        category = self.filter.currentData()
        self.table.clear()
        for paper in self.report["items"]:
            if category and category not in paper["categories"]:
                continue
            body = _BODY.get(paper["body_status"], "未知")
            if body in ("已索引", "旧版索引") and "no_body" in paper["categories"]:
                body = "无正文"
            reason = paper["reason"]
            if len(paper["attachments"]) > 1:
                reason = f"共 {len(paper['attachments'])} 份，" + reason
            row = W.QTreeWidgetItem([str(paper["paper_id"]), paper["title"],
                                     self.report["labels"][paper["status"]],
                                     str(paper["pages"]) if paper["pages"] is not None else "—",
                                     _INTEGRITY[paper["integrity"]], body, reason])
            row.setData(0, C.Qt.UserRole, paper)
            row.setToolTip(1, paper["title"])
            row.setToolTip(6, reason)
            self.table.addTopLevelItem(row)
        self.table.setCurrentItem(self.table.topLevelItem(0))
        self._details()

    def _details(self):
        rows = self.table.selectedItems()
        self.locate_button.setEnabled(bool(rows))
        if not rows:
            self.details.setPlainText("当前分类没有文献。")
            return
        paper = rows[0].data(0, C.Qt.UserRole)
        lines = [f"DOI  {paper['doi'] or '待补'}    ·    正文 {paper['body_chars']} 字符"]
        for check in paper["attachments"]:
            pages = "" if check["pages"] is None else f"  ·  {check['pages']} 页"
            lines.append(f"{check['asset_id'] or 'PDF'}  ·  {check['reason']}{pages}"
                         f"  ·  SHA-256 {_INTEGRITY[check['integrity']]}")
        self.details.setPlainText("\n".join(lines))

    def _locate(self):
        rows = self.table.selectedItems()
        if rows:
            self.locate.emit(rows[0].data(0, C.Qt.UserRole)["paper_id"])
            self.accept()

    def export(self):
        path, _ = W.QFileDialog.getSaveFileName(self, "导出全部体检明细", "quality.json", "JSON (*.json)")
        if path:
            try:
                Path(path).write_text(json.dumps(self.report, ensure_ascii=False, indent=2), encoding="utf-8")
            except OSError as exc:
                W.QMessageBox.warning(self, "导出失败", str(exc))
