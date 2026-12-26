"""右栏:文献详情——字段、按钮、AI 助手、Markdown 预览。

这里只管画与收集表单;真正的接口调用都经 ``win.run`` 放到工作线程,结果回到主线程再更新。
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from PySide6 import QtCore, QtGui, QtWidgets

from .. import paths
from ..api import friendly_error
from ..logic import texts
from . import theme
from .icons import icon
from .flow import FlowLayout
from .markdown_view import MarkdownView
from .widgets import confirm, text_dialog


def _dumps(obj: Any) -> str:
    """The page's JSON.stringify(): compact, Chinese as is."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


class DetailPane(QtWidgets.QScrollArea):
    def __init__(self, win, parent=None) -> None:
        super().__init__(parent)
        self.win = win
        self.setObjectName("literature-detail")
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setMinimumWidth(325)
        self.paper_id: int | None = None
        self._drafts: dict[int, tuple[dict, dict, int | None]] = {}
        self._saving: set[int] = set()
        self.show_empty()

    # ---- empty / filled -----------------------------------------------------
    def show_empty(self) -> None:
        self._remember_draft()
        self.paper_id = None
        body = QtWidgets.QWidget()
        body.setObjectName("detail-body")
        box = QtWidgets.QVBoxLayout(body)
        box.setContentsMargins(26, 28, 26, 24)
        box.setSpacing(12)
        image = theme.label("")
        image.setPixmap(icon("file", theme.ACCENT).pixmap(38, 38))
        box.addStretch(1)
        box.addWidget(image)
        box.addWidget(theme.label("选择一篇文献", "title"))
        box.addWidget(theme.label("单击标题查看详情，双击标题打开已有 PDF。", "body-text", wrap=True))
        box.addSpacing(14)
        for keys, label in (("Ctrl + K", "搜索文献"), ("↑   ↓", "在列表中浏览"),
                            ("空格", "勾选当前文献"), ("Ctrl + A", "勾选当前列表")):
            row = QtWidgets.QHBoxLayout()
            key = theme.label(keys, "shortcut-key")
            key.setAlignment(QtCore.Qt.AlignCenter)
            key.setFixedWidth(72)
            row.addWidget(key)
            row.addSpacing(6)
            row.addWidget(theme.label(label, "hint"))
            row.addStretch(1)
            box.addLayout(row)
        box.addStretch(2)
        self.setWidget(body)

    def show_paper(self, d: dict) -> None:
        self._remember_draft()
        same_paper = self.paper_id == d["id"]
        tab_index = self.tabs.currentIndex() if same_paper else 0
        scroll_y = self.verticalScrollBar().value() if same_paper else 0
        self.paper_id = d["id"]
        pid = d["id"]
        body = QtWidgets.QWidget()
        body.setObjectName("detail-body")
        v = QtWidgets.QVBoxLayout(body)
        v.setContentsMargins(22, 18, 22, 16)
        v.setSpacing(12)
        heading = QtWidgets.QHBoxLayout()
        heading.addWidget(theme.label("文献详情", "detail-heading"))
        heading.addStretch(1)
        self.draft_status = theme.label("", "note")
        heading.addWidget(self.draft_status)
        v.addLayout(heading)
        v.addWidget(theme.label(d.get("title") or d.get("folder") or "", "title", wrap=True))
        v.addWidget(theme.label("、".join(d.get("authors") or ["未知作者"]), "hint", wrap=True))
        meta = " · ".join(str(d[key]) for key in ("journal", "year", "volume", "issue", "pages") if d.get(key))
        if meta:
            v.addWidget(theme.label(meta, "hint", wrap=True))

        # ---- actions: two rows, same buttons in the same order as the page. A flow layout,
        # so that a narrow pane wraps them instead of pushing some past the right edge
        row1 = FlowLayout(h_gap=6, v_gap=6)
        self.b_pdf = theme.button("打开PDF", "primary", slot=lambda: self.win.open_pdf(pid, d.get("pdf_status")))
        self.b_pdf.setEnabled(d.get("pdf_status") == "available")
        self.b_md = theme.button("预览MD", slot=self.load_md)
        self.b_save = theme.button("保存修改", "primary", tip="Ctrl+S 保存当前题录", slot=self.save)
        self.b_enrich = theme.button("补全元数据", slot=self.enrich)
        self.b_enrich_smart = theme.button("智能补齐", tip="智能补齐:Elsevier按标题搜索,未命中则读MD用DeepSeek识别",
                                           slot=self.smart_enrich)
        self.tabs = QtWidgets.QTabWidget()
        self.tabs.setObjectName("paper-tabs")
        self.tabs.setDocumentMode(True)
        self.tabs.setUsesScrollButtons(True)
        self.tabs.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        overview, edit_page, attachments, citations, ai_page = (QtWidgets.QWidget() for _ in range(5))
        for page, caption in zip((overview, edit_page, attachments, citations, ai_page),
                                 ("概览", "编辑", "附件", "题录", "AI 助手")):
            page.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Ignored)
            self.tabs.addTab(page, caption)
        self.b_pdf.setIcon(icon("file", "white"))
        self.b_pdf.setVisible(self.b_pdf.isEnabled())
        row1.addWidget(self.b_pdf)
        if not self.b_pdf.isEnabled():
            get_pdf = theme.button("获取全文", "primary", slot=lambda: self.win.acquire.start([pid]))
            get_pdf.setIcon(icon("download", "white"))
            row1.addWidget(get_pdf)
        row1.addWidget(theme.button("复制引用", slot=self.copy_citation))
        row1.addWidget(theme.button("问这篇…", slot=lambda: self.tabs.setCurrentWidget(ai_page)))
        v.addLayout(row1)
        v.addWidget(self.tabs, 1)
        ov = QtWidgets.QVBoxLayout(overview)
        form_page = QtWidgets.QVBoxLayout(edit_page)
        attachments_page = QtWidgets.QVBoxLayout(attachments)
        citations_page = QtWidgets.QVBoxLayout(citations)
        row2 = FlowLayout(h_gap=6, v_gap=6)
        self.b_cite_bib = theme.button("引用 BibTeX", slot=lambda: self.show_citation("bibtex"))
        self.b_cite_gbt = theme.button("引用 GB/T 7714", slot=lambda: self.show_citation("gbt7714"))
        self.b_convert = theme.button("转MD (MinerU)", slot=self.convert)
        self.b_download = theme.button("获取PDF", slot=lambda: self.win.acquire.start([pid]))
        self.b_delrow = theme.button("移出库", tip="仅删数据库记录,不动磁盘文件", slot=self.remove_record)
        for b in (self.b_md, self.b_convert, self.b_download):
            row2.addWidget(b)
        attachments_page.addLayout(row2)
        citations_page.addWidget(self.b_cite_bib)
        citations_page.addWidget(self.b_cite_gbt)
        edit_actions = FlowLayout(h_gap=6, v_gap=6)
        discard = theme.button("放弃草稿", slot=self.discard_draft)
        for b in (self.b_save, discard, self.b_enrich, self.b_enrich_smart, self.b_delrow):
            edit_actions.addWidget(b)
        form_page.addLayout(edit_actions)
        self.b_save.setEnabled(pid not in self._saving)
        self.win.sync_download_tip()          # 「获取PDF」的悬停说明跟着链路栏走

        # ---- the form
        form = QtWidgets.QGridLayout()
        form.setHorizontalSpacing(6)
        form.setVerticalSpacing(6)
        line = QtWidgets.QLineEdit
        self.f_title, self.f_year, self.f_journal = line(), line(), line()
        self.f_volume, self.f_issue, self.f_pages, self.f_doi = line(), line(), line(), line()
        self.f_authors, self.f_keywords = line(), line()
        for edit in (self.f_title, self.f_year, self.f_journal, self.f_volume, self.f_issue,
                     self.f_pages, self.f_doi, self.f_authors, self.f_keywords):
            edit.setMinimumWidth(70)            # two of them side by side must fit a narrow pane
        self.f_notes = QtWidgets.QPlainTextEdit()
        self.f_notes.setMinimumHeight(84)
        self.f_notes.setPlaceholderText("记录阅读笔记…")
        self.f_authors.setToolTip("多位作者用英文分号分隔")
        self.f_keywords.setToolTip("多个关键词用英文逗号分隔")
        self.f_title.setText(str(d.get("title") or ""))
        self.f_year.setText("" if d.get("year") is None else str(d.get("year")))
        self.f_journal.setText(str(d.get("journal") or ""))
        self.f_volume.setText(str(d.get("volume") or ""))
        self.f_issue.setText(str(d.get("issue") or ""))
        self.f_pages.setText(str(d.get("pages") or ""))
        self.f_doi.setText(str(d.get("doi") or ""))
        self.f_authors.setText("; ".join(d.get("authors") or []))
        self.f_keywords.setText(", ".join(d.get("keywords") or []))
        self.f_notes.setPlainText(str(d.get("notes") or ""))
        self._original_values = self.values()
        self._revision = d.get("revision")
        draft = self._drafts.get(pid)
        if draft:
            current, self._original_values, self._revision = draft
            for key, value in current.items():
                widget = getattr(self, f"f_{key}")
                if key == "notes":
                    widget.setPlainText(value)
                else:
                    joined = ("; " if key == "authors" else ", ").join(value) if isinstance(value, list) else value
                    widget.setText(joined)

        for key in self._original_values:
            field = getattr(self, f"f_{key}")
            field.textChanged.connect(self._mark_changes)
            if key != "notes":
                field.setCursorPosition(0)
        self._mark_changes()

        def two(row: int, label_a: str, widget_a, label_b: str, widget_b) -> None:
            form.addWidget(theme.label(label_a), row, 0)
            form.addWidget(widget_a, row, 1)
            form.addWidget(theme.label(label_b), row, 2)
            form.addWidget(widget_b, row, 3)

        def span(row: int, label: str, widget) -> None:
            form.addWidget(theme.label(label), row, 0)
            form.addWidget(widget, row, 1, 1, 3)

        span(0, texts.FIELD_LABELS["title"], self.f_title)
        span(1, "作者", self.f_authors)
        span(2, "期刊", self.f_journal)
        two(3, "年份", self.f_year, "页码", self.f_pages)
        two(4, "卷", self.f_volume, "期", self.f_issue)
        span(5, "DOI", self.f_doi)
        span(6, "关键词", self.f_keywords)
        span(7, "笔记", self.f_notes)
        tags = FlowLayout(h_gap=6, v_gap=4)
        for t in d.get("tags") or []:
            chip = theme.tool_button(f"{t} ×", tip=f"去掉标签「{t}」",
                                     slot=lambda _t=t: self.remove_tag(_t), object_name="tag")
            chip.setAutoRaise(True)
            tags.addWidget(chip)
        if not (d.get("tags") or []):
            lbl = theme.label("无", "muted")
            tags.addWidget(lbl)
        form.setColumnStretch(1, 3)
        form.setColumnStretch(3, 2)
        form_page.addLayout(form)

        # ---- provenance, paths, abstract
        prov = {p["field"]: f"{p['source']} ({float(p['confidence']):.2f})"
                for p in d.get("provenance") or []}
        prov_text = " · ".join(f"{texts.FIELD_LABELS[f]}={prov[f]}"
                              for f in texts.FIELD_LABELS if f in prov) or "—"
        form_page.addWidget(theme.label(f"字段来源: {prov_text}", "hint", wrap=True))
        form_page.addStretch(1)
        files = d.get("files") or []
        pdf_file = next((f for f in files if f.get("kind") == "pdf"), None)
        md_file = next((f for f in files if f.get("kind") == "md"), None)
        img_count = sum(1 for f in files if f.get("kind") == "image")
        attachments_page.addWidget(theme.label(f"PDF: {pdf_file.get('path') if pdf_file else '—'}", "hint", wrap=True))
        attachments_page.addWidget(theme.label(f"MD: {md_file.get('path') if md_file else '—'} · images×{img_count}",
                                                "hint", wrap=True))
        ov.addWidget(theme.label("摘要", "section-heading"))
        ov.addWidget(theme.label(d.get("abstract") or "暂无摘要", "body-text", wrap=True))
        ov.addSpacing(12)
        ov.addWidget(theme.label("全文与附件", "section-heading"))
        if d.get("pdf_status") == "available":
            ov.addWidget(self._attachment("PDF", "PDF 原文", "已存入本库", lambda: self.win.open_pdf(pid)))
        else:
            ov.addWidget(self._attachment("PDF", "获取全文", "待获取", lambda: self.win.acquire.start([pid])))
        if d.get("md_status") == "available":
            ov.addWidget(self._attachment("MD", "Markdown 正文", "已存入本库", self.load_md))
        ov.addSpacing(12)
        ov.addWidget(theme.label("标签", "section-heading"))
        ov.addLayout(tags)
        if d.get("doi"):
            doi = d["doi"]
            doi_row = QtWidgets.QHBoxLayout()
            doi_row.addWidget(theme.label(f"DOI  {doi}", "hint", wrap=True), 1)
            copy = theme.tool_button("", "复制 DOI", lambda: self.win._copy_paper_field(doi, "DOI"))
            copy.setObjectName("chrome")
            copy.setAccessibleName("复制 DOI")
            copy.setIcon(icon("copy"))
            doi_row.addWidget(copy)
            ov.addLayout(doi_row)
        ov.addStretch(1)
        citations_page.addStretch(1)

        # ---- AI assistant
        ai = QtWidgets.QFrame()
        ai.setObjectName("card")
        av = QtWidgets.QVBoxLayout(ai)
        av.setContentsMargins(10, 8, 10, 10)
        av.addWidget(theme.label("针对当前文献提问", "group-title"))
        abtn = FlowLayout(h_gap=6, v_gap=6)
        abtn.addWidget(theme.button("AI 摘要", slot=lambda: self.run_ai("summarize")))
        abtn.addWidget(theme.button("研究要点", slot=lambda: self.run_ai("keypoints")))
        abtn.addWidget(theme.button("标签建议", slot=self.suggest_tags))
        abtn.addWidget(theme.button("相似文献 Top5", slot=self.show_similar))
        av.addLayout(abtn)
        qrow = QtWidgets.QHBoxLayout()
        self.ai_question = QtWidgets.QLineEdit()
        self.ai_question.setPlaceholderText("就这篇文献提问…")
        self.ai_ask = theme.button("问这篇", slot=lambda: self.ask())
        self.ai_question.returnPressed.connect(self.ask)
        qrow.addWidget(self.ai_question, 1)
        qrow.addWidget(self.ai_ask)
        av.addLayout(qrow)
        self.ai_result = theme.label("", "abstract", wrap=True)
        self.ai_result.setVisible(False)
        av.addWidget(self.ai_result)
        self.ai_extra = FlowLayout()
        av.addLayout(self.ai_extra)
        ai_layout = QtWidgets.QVBoxLayout(ai_page)
        ai_layout.addWidget(ai)
        ai_layout.addStretch(1)

        # ---- Markdown preview
        self._attachments_page = attachments
        attachments_page.addWidget(theme.label("Markdown 预览", "group-title"))
        self.md = MarkdownView(fetch=self.win.api.get_bytes, base_url=self.win.api.base)
        self.md.setVisible(False)
        self.md_search = QtWidgets.QLineEdit()
        self.md_search.setPlaceholderText("在正文中查找")
        self.md_search.setVisible(False)
        self.md_search.returnPressed.connect(self.find_markdown)
        md_find = QtGui.QShortcut(QtGui.QKeySequence.StandardKey.Find, attachments)
        md_find.setContext(QtCore.Qt.ShortcutContext.WidgetWithChildrenShortcut)
        md_find.activated.connect(self.md_search.setFocus)
        attachments_page.addWidget(self.md_search)
        attachments_page.addWidget(self.md, 1)
        self.tabs.setCurrentIndex(tab_index)
        self.setWidget(body)
        self.verticalScrollBar().setValue(scroll_y)

    def _mark_changes(self):
        if self.paper_id is None:
            return
        dirty = self.values() != self._original_values
        self.draft_status.setText("保存中…" if self.paper_id in self._saving
                                  else ("有未保存的修改" if dirty else ""))
        self.tabs.setTabText(1, "编辑 ·" if dirty else "编辑")

    @staticmethod
    def _attachment(kind: str, caption: str, state: str, slot) -> QtWidgets.QWidget:
        row = QtWidgets.QFrame()
        row.setObjectName("attachment-row")
        line = QtWidgets.QHBoxLayout(row)
        line.setContentsMargins(8, 6, 8, 6)
        badge = theme.label(kind, "pdf-badge" if kind == "PDF" else "attachment-type")
        badge.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        badge.setFixedSize(37, 30)
        button = theme.nav_button(f"{caption}  ›", state, slot)
        button.setObjectName("attachment")
        button.setAccessibleDescription(state)
        line.addWidget(badge)
        line.addWidget(button, 1)
        return row

    def _remember_draft(self) -> None:
        if self.paper_id is None:
            return
        current = self.values()
        if current != self._original_values:
            self._drafts[self.paper_id] = (current, self._original_values, self._revision)
        else:
            self._drafts.pop(self.paper_id, None)

    def has_drafts(self) -> bool:
        self._remember_draft()
        return bool(self._drafts)

    def discard_draft(self) -> None:
        if self.paper_id is None or self.paper_id in self._saving:
            return
        if self.values() == self._original_values:
            return
        if not confirm(self.win, "放弃这篇文献的草稿，并重新读取库内题录？"):
            return
        pid = self.paper_id
        self.paper_id = None
        self._drafts.pop(pid, None)
        self.win.select_paper(pid)

    def copy_citation(self) -> None:
        pid = self.paper_id
        if pid is None:
            return

        def done(result: dict) -> None:
            citation = result.get("text")
            if citation:
                QtWidgets.QApplication.clipboard().setText(citation)
                self.win.toast("已复制引用")

        self._op("复制引用", lambda: self.win.api.get(paths.PAPER_CITE.format(pid), format="gbt7714"), done)

    # ---- what the form holds (the PATCH body, exactly as the page builds it)
    def values(self) -> dict:
        def val(w: QtWidgets.QWidget) -> str:
            return (w.toPlainText() if isinstance(w, QtWidgets.QPlainTextEdit) else w.text()).strip()

        return {
            "title": val(self.f_title), "year": val(self.f_year), "journal": val(self.f_journal),
            "volume": val(self.f_volume), "issue": val(self.f_issue), "pages": val(self.f_pages),
            "doi": val(self.f_doi),
            "authors": [s.strip() for s in val(self.f_authors).split(";") if s.strip()],
            "keywords": [s.strip() for s in val(self.f_keywords).split(",") if s.strip()],
            "notes": val(self.f_notes),
        }

    def _op(self, name: str, fn: Callable, done: Callable | None = None, fail: Callable | None = None) -> None:
        self.win.run(name, fn, done=done, fail=fail)

    def _ai_busy(self, text: str) -> QtWidgets.QLabel:
        self.tabs.setCurrentIndex(self.tabs.count() - 1)
        self._clear(self.ai_extra)
        self.ai_result.setText(text)
        self.ai_result.setVisible(True)
        return self.ai_result

    @staticmethod
    def _clear(flow: FlowLayout) -> None:
        flow.clear()

    # ---- buttons ------------------------------------------------------------
    def load_md(self) -> None:
        pid = self.paper_id
        if pid is None:
            return
        view = self.md

        def job() -> dict:
            return self.win.api.get(paths.PAPER_MARKDOWN.format(pid))

        def done(d: dict) -> None:
            if self.paper_id != pid or self.md is not view:
                return
            self.tabs.setCurrentWidget(self._attachments_page)
            self.md.show_html(d.get("html") or "")
            self.md.setVisible(True)
            self.md_search.setVisible(True)
            self.win.note_read(pid)
        self._op("读取 Markdown", job, done)

    def find_markdown(self) -> None:
        query = self.md_search.text().strip()
        if not query or self.md.find(query):
            return
        cursor = self.md.textCursor()
        cursor.movePosition(QtGui.QTextCursor.MoveOperation.Start)
        self.md.setTextCursor(cursor)
        if not self.md.find(query):
            self.win.toast("正文中未找到匹配文字")

    def save(self) -> None:
        pid = self.paper_id
        if pid is None or pid in self._saving:
            return
        current = self.values()
        original = getattr(self, "_original_values", {})
        # Only send fields the user actually changed. This preserves automatic
        # provenance for untouched fields and distinguishes an intentional clear.
        body = {k: v for k, v in current.items() if original.get(k) != v}
        if not body:
            self.win.toast("没有需要保存的修改")
            return
        revision = self._revision
        self._saving.add(pid)
        self.b_save.setEnabled(False)
        self._mark_changes()

        def job() -> dict:
            payload = dict(body)
            if revision is not None:
                payload["expected_revision"] = revision
            return self.win.api.patch(paths.PAPER.format(pid), payload)

        def done(r: dict) -> None:
            changed = r.get("changed") or body
            self._saving.discard(pid)
            new_revision = r.get("revision", revision)
            if self.paper_id == pid:
                self._original_values = current
                self._revision = new_revision
                self.b_save.setEnabled(True)
                self._mark_changes()
                self._remember_draft()
                if self.values() == current:
                    self.win.select_paper(pid)
            elif pid in self._drafts:
                draft, _, _ = self._drafts[pid]
                if draft == current:
                    self._drafts.pop(pid)
                else:
                    self._drafts[pid] = (draft, current, new_revision)
            self.win.toast("已保存(仅修改字段标记为 manual,置信度1.0): "
                           + (", ".join(changed) or "无变化"))
            self.win.refresh_stats()
            self.win.refresh_papers()
        def fail(error) -> None:
            self._saving.discard(pid)
            if self.paper_id == pid:
                self.b_save.setEnabled(True)
                self._mark_changes()
            self.win.toast(str(error), True)

        self._op("保存修改", job, done, fail)

    def enrich(self) -> None:
        pid = self.paper_id
        self.win.toast("正在通过 Crossref / OpenAlex 补全…")

        def job() -> dict:
            return self.win.api.post(paths.ENRICH.format(pid))

        def done(res: dict) -> None:
            self.win.toast("补全结果: " + _dumps(res))
            if self.win.selected_id == pid:
                self.win.select_paper(pid)
            self.win.refresh_stats()
            self.win.refresh_papers()
        self._op("补全元数据", job, done)

    def smart_enrich(self) -> None:
        pid = self.paper_id
        self.win.toast("智能补齐中: 先查 Elsevier, 未命中则读 MD 用 DeepSeek 识别…")

        def job() -> dict:
            return self.win.api.post(paths.ENRICH_SMART.format(pid))

        def done(res: dict) -> None:
            a, b = res.get("elsevier") or {}, res.get("deepseek") or {}
            parts = []
            if a.get("hit"):
                parts.append("Elsevier命中:" + (",".join(a.get("filled") or []) or "无新字段"))
            else:
                parts.append("Elsevier未命中")
            if b.get("error"):
                parts.append("DeepSeek:" + str(b["error"]))
            elif b.get("filled"):
                parts.append("DeepSeek补:" + ",".join(b["filled"]))
            else:
                parts.append("DeepSeek无新字段")
            remaining = res.get("remaining")
            self.win.toast("智能补齐: " + " | ".join(parts)
                           + (" | 仍缺:" + ",".join(remaining) if remaining else " | 全部齐全"))
            if self.win.selected_id == pid:
                self.win.select_paper(pid)
            self.win.refresh_stats()
            self.win.refresh_papers()

        def fail(e: Exception) -> None:
            self.win.toast("智能补齐失败: " + str(e), True)
        self._op("智能补齐", job, done, fail)

    def convert(self) -> None:
        pid = self.paper_id

        def job() -> dict:
            return self.win.api.post(paths.CONVERT.format(pid))

        def done(r: dict) -> None:
            self.win.toast("MinerU: " + _dumps(r))

        def fail(e: Exception) -> None:
            self.win.toast("转MD不可用: " + str(e), True)
            self.win.refresh_jobs()
        self._op("转MD", job, done, fail)

    def show_citation(self, fmt: str) -> None:
        pid = self.paper_id
        label = "BibTeX" if fmt == "bibtex" else "GB/T 7714"

        def job() -> dict:
            return self.win.api.get(paths.PAPER_CITE.format(pid), format=fmt)

        def done(r: dict) -> None:
            text = r.get("text") or ""

            def copy() -> None:
                QtGui.QGuiApplication.clipboard().setText(text)
                self.win.toast(f"{label} 已复制到剪贴板")
            text_dialog(self.win, f"引用 {label}", text,
                        tip=f"{label}(可以直接选中复制;「复制到剪贴板」整段复制)", copy=copy)
            copy()

        def fail(e: Exception) -> None:
            self.win.toast("引用生成失败: " + str(e), True)
        self._op("引用", job, done, fail)

    def remove_record(self) -> None:
        pid = self.paper_id
        if not confirm(self.win, "只删除数据库记录,磁盘文件保持原样。继续?"):
            return

        def job() -> dict:
            return self.win.api.delete(paths.PAPER.format(pid))

        def done(_r: dict) -> None:
            self.win.toast("已移出库(文件未动)")
            # 单篇删除与批量移除保持一致:同步刷新统计、列表与分组计数
            self.win.refresh_stats()
            self.win.refresh_papers()
            self.win.refresh_groups()
            self.win.checked.discard(pid)
            self.win.refresh_bulkbar()
            if self.win.selected_id == pid:
                self.win.select_paper(None)
            self._drafts.pop(pid, None)
        self._op("移出库", job, done)

    def remove_tag(self, tag: str) -> None:
        pid = self.paper_id

        def job() -> dict:
            return self.win.api.delete(paths.PAPER_TAGS.format(pid), name=tag)

        def done(_r: dict) -> None:
            if self.win.selected_id == pid:
                self.win.select_paper(pid)
            self.win.refresh_stats()
        self._op("去掉标签", job, done)

    # ---- AI -------------------------------------------------------------------
    def run_ai(self, kind: str, question: str | None = None) -> None:
        pid = self.paper_id
        box = self._ai_busy("AI 处理中…(调用将记入 ai_runs / api_usage)")

        def job() -> dict:
            if kind == "ask":
                return self.win.api.post(paths.AI_ASK.format(pid), {"question": question})
            return self.win.api.post(paths.AI.format(pid, kind))

        def done(r: dict) -> None:
            text = r.get("content") or _dumps(r)
            if kind == "ask" and isinstance(r.get("snippets"), list) and r["snippets"]:
                text += "\n\n引用片段(本地检索自本文):\n" + "\n".join(
                    "· " + re.sub(r"\s+", " ", str(s))[:120] for s in r["snippets"])
            box.setText(text)
            self.win.toast(f"AI 完成(模型 {r.get('model')},已记账)")

        def fail(e: Exception) -> None:
            box.setVisible(False)
            self.win.toast(friendly_error(e, "AI"), True)
        self._op("AI", job, done, fail)

    def ask(self) -> None:
        q = self.ai_question.text().strip()
        if not q:
            self.win.toast("请先输入问题")
            return
        self.run_ai("ask", q)

    def show_similar(self) -> None:
        pid = self.paper_id
        box = self._ai_busy("计算相似文献中…")

        def job() -> dict:
            return self.win.api.get(paths.PAPER_SIMILAR.format(pid), top=5)

        def done(r: dict) -> None:
            items = r.get("items") or []
            if not items:
                box.setText("无相似文献(特征均无重叠)")
                return
            box.setText(f"Top {len(items)} 相似文献   {r.get('method') or ''}")
            for it in items:
                row = QtWidgets.QWidget()
                h = QtWidgets.QHBoxLayout(row)
                h.setContentsMargins(0, 0, 0, 0)
                h.addWidget(theme.tag(f"相似度 {it.get('score')}"))
                link = theme.nav_button((it.get("title") or "")[:70] or "(无标题)", tip="在列表中选中这篇")
                link.clicked.connect(lambda _checked=False, _p=it: self.win.select_paper(_p["paper_id"]))
                h.addWidget(link, 1)
                h.addWidget(theme.label(f"{it.get('year') if it.get('year') is not None else '?'} · "
                                        f"{it.get('journal') or ''} · {it.get('folder') or ''}", "hint"))
                self.ai_extra.addWidget(row)

        def fail(e: Exception) -> None:
            box.setVisible(False)
            self.win.toast(friendly_error(e, "相似文献"), True)
        self._op("相似文献", job, done, fail)

    def suggest_tags(self) -> None:
        pid = self.paper_id
        box = self._ai_busy("生成标签建议中…")

        def job() -> dict:
            return self.win.api.post(paths.AI.format(pid, "tags"))

        def done(r: dict) -> None:
            box.setText("建议标签(点击应用):")
            for t in r.get("tags") or []:
                b = theme.tool_button("+" + str(t), object_name="tag", tip=f"添加标签「{t}」")

                def apply(_checked=False, _t=t, _b=b) -> None:
                    def add() -> dict:
                        return self.win.api.post(paths.PAPER_TAGS.format(pid), {"name": _t})

                    def ok(_r: dict) -> None:
                        _b.setEnabled(False)
                        self.win.toast(f"已添加标签:{_t}")

                    def bad(e: Exception) -> None:
                        self.win.toast("添加失败: " + str(e), True)
                    self._op("添加标签", add, ok, bad)
                b.clicked.connect(apply)
                self.ai_extra.addWidget(b)

        def fail(e: Exception) -> None:
            box.setVisible(False)
            self.win.toast(friendly_error(e, "AI 标签"), True)
        self._op("AI 标签", job, done, fail)
