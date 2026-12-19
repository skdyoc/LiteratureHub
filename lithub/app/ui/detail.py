"""右栏:文献详情。字段、按钮、AI 助手、Markdown 预览与页面的 ``selectPaper()`` 一一对应。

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
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.setMinimumWidth(300)
        self.paper_id: int | None = None
        self.md = MarkdownView(fetch=win.api.get_bytes, base_url=win.api.base)
        self.show_empty()

    # ---- empty / filled -----------------------------------------------------
    def show_empty(self) -> None:
        self.paper_id = None
        lbl = QtWidgets.QLabel("← 在列表中选择一篇文献")
        lbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
        lbl.setObjectName("hint")
        self.setWidget(lbl)

    def show_paper(self, d: dict) -> None:
        self.paper_id = d["id"]
        pid = d["id"]
        body = QtWidgets.QWidget()
        v = QtWidgets.QVBoxLayout(body)
        v.setContentsMargins(12, 12, 12, 12)
        v.setSpacing(8)
        v.addWidget(theme.label(d.get("title") or d.get("folder") or "", "title", wrap=True))

        # ---- actions: two rows, same buttons in the same order as the page. A flow layout,
        # so that a narrow pane wraps them instead of pushing some past the right edge
        row1 = FlowLayout(h_gap=6, v_gap=6)
        self.b_pdf = theme.button("打开PDF", slot=lambda: self.win.open_pdf(pid, d.get("pdf_status")))
        self.b_pdf.setEnabled(d.get("pdf_status") == "available")
        self.b_md = theme.button("预览MD", slot=self.load_md)
        self.b_save = theme.button("保存修改", slot=self.save)
        self.b_enrich = theme.button("补全元数据", slot=self.enrich)
        self.b_enrich_smart = theme.button("智能补齐", tip="智能补齐:Elsevier按标题搜索,未命中则读MD用DeepSeek识别",
                                           slot=self.smart_enrich)
        for b in (self.b_pdf, self.b_md, self.b_save, self.b_enrich, self.b_enrich_smart):
            row1.addWidget(b)
        v.addLayout(row1)
        row2 = FlowLayout(h_gap=6, v_gap=6)
        self.b_cite_bib = theme.button("引用 BibTeX", slot=lambda: self.show_citation("bibtex"))
        self.b_cite_gbt = theme.button("引用 GB/T 7714", slot=lambda: self.show_citation("gbt7714"))
        self.b_convert = theme.button("转MD (MinerU)", slot=self.convert)
        self.b_download = theme.button("获取PDF", slot=lambda: self.win.acquire.start([pid]))
        self.b_delrow = theme.button("移出库", tip="仅删数据库记录,不动磁盘文件", slot=self.remove_record)
        for b in (self.b_cite_bib, self.b_cite_gbt, self.b_convert, self.b_download, self.b_delrow):
            row2.addWidget(b)
        v.addLayout(row2)
        self.win.sync_download_tip()          # 「获取PDF」的悬停说明跟着链路栏走

        # ---- the form
        form = QtWidgets.QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(6)
        line = QtWidgets.QLineEdit
        self.f_title, self.f_year, self.f_journal = line(), line(), line()
        self.f_volume, self.f_issue, self.f_pages, self.f_doi = line(), line(), line(), line()
        self.f_authors, self.f_keywords = line(), line()
        for edit in (self.f_title, self.f_year, self.f_journal, self.f_volume, self.f_issue,
                     self.f_pages, self.f_doi, self.f_authors, self.f_keywords):
            edit.setMinimumWidth(70)            # two of them side by side must fit a narrow pane
        self.f_notes = QtWidgets.QPlainTextEdit()
        self.f_notes.setFixedHeight(44)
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

        def two(row: int, label_a: str, widget_a, label_b: str, widget_b) -> None:
            form.addWidget(theme.label(label_a), row, 0)
            form.addWidget(widget_a, row, 1)
            form.addWidget(theme.label(label_b), row, 2)
            form.addWidget(widget_b, row, 3)

        def span(row: int, label: str, widget) -> None:
            form.addWidget(theme.label(label), row, 0)
            form.addWidget(widget, row, 1, 1, 3)

        span(0, texts.FIELD_LABELS["title"], self.f_title)
        two(1, "年份", self.f_year, "期刊", self.f_journal)
        two(2, "卷", self.f_volume, "期", self.f_issue)
        two(3, "页码", self.f_pages, "DOI", self.f_doi)
        span(4, "作者", self.f_authors)
        span(5, "关键词", self.f_keywords)
        span(6, "笔记", self.f_notes)
        tags = FlowLayout(h_gap=6, v_gap=4)
        for t in d.get("tags") or []:
            chip = theme.tool_button(f"{t} ✕", tip=f"去掉标签「{t}」",
                                     slot=lambda _t=t: self.remove_tag(_t), object_name="tag")
            chip.setAutoRaise(True)
            tags.addWidget(chip)
        if not (d.get("tags") or []):
            lbl = theme.label("无", "muted")
            tags.addWidget(lbl)
        form.addWidget(theme.label("标签"), 7, 0)
        form.addLayout(tags, 7, 1, 1, 3)
        form.setColumnStretch(1, 3)
        form.setColumnStretch(3, 2)
        v.addLayout(form)

        # ---- provenance, paths, abstract
        prov = {p["field"]: f"{p['source']} ({float(p['confidence']):.2f})"
                for p in d.get("provenance") or []}
        prov_text = " · ".join(f"{texts.FIELD_LABELS[f]}={prov[f]}"
                              for f in texts.FIELD_LABELS if f in prov) or "—"
        v.addWidget(theme.label(f"字段来源: {prov_text}", "hint", wrap=True))
        files = d.get("files") or []
        pdf_file = next((f for f in files if f.get("kind") == "pdf"), None)
        md_file = next((f for f in files if f.get("kind") == "md"), None)
        img_count = sum(1 for f in files if f.get("kind") == "image")
        v.addWidget(theme.label(f"PDF: {pdf_file.get('path') if pdf_file else '—'}", "hint", wrap=True))
        v.addWidget(theme.label(f"MD: {md_file.get('path') if md_file else '—'} · images×{img_count}",
                                "hint", wrap=True))
        v.addWidget(theme.label("摘要"))
        abstract = theme.label(d.get("abstract") or "(暂无)", "abstract", wrap=True)
        v.addWidget(abstract)

        # ---- AI assistant
        ai = QtWidgets.QFrame()
        ai.setObjectName("card")
        av = QtWidgets.QVBoxLayout(ai)
        av.setContentsMargins(10, 8, 10, 10)
        av.addWidget(theme.label("AI 助手(模型与调用记录见顶栏知识库问答说明)", "group-title"))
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
        v.addWidget(ai)

        # ---- Markdown preview
        v.addWidget(theme.label("Markdown 预览(服务端安全渲染)", "group-title"))
        self.md.clear_cache()
        self.md.setVisible(False)
        v.addWidget(self.md, 1)
        v.addStretch(1)
        self.setWidget(body)

    # ---- what the form holds (the PATCH body, exactly as the page builds it)
    def values(self) -> dict:
        def val(w: QtWidgets.QWidget) -> str:          # single-line box or the multi-line notes area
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
        self._clear(self.ai_extra)
        self.ai_result.setText(text)
        self.ai_result.setVisible(True)
        return self.ai_result

    @staticmethod
    def _clear(flow: FlowLayout) -> None:
        flow.clear()

    # ---- buttons ------------------------------------------------------------
    def load_md(self) -> None:
        def job() -> dict:
            return self.win.api.get(paths.PAPER_MARKDOWN.format(self.paper_id))
        def done(d: dict) -> None:
            self.md.show_html(d.get("html") or "")
            self.md.setVisible(True)
        self._op("读取 Markdown", job, done)

    def save(self) -> None:
        pid, body = self.paper_id, self.values()

        def job() -> dict:
            return self.win.api.patch(paths.PAPER.format(pid), body)

        def done(r: dict) -> None:
            changed = r.get("changed") or {}
            self.win.toast("已保存(标记为 manual,置信度1.0,不会被自动来源覆盖): "
                           + (", ".join(changed) or "无变化"))
            self.win.refresh_stats()
            self.win.refresh_papers()
        self._op("保存修改", job, done)

    def enrich(self) -> None:
        pid = self.paper_id
        self.win.toast("正在通过 Crossref / OpenAlex 补全…")

        def job() -> dict:
            return self.win.api.post(paths.ENRICH.format(pid))

        def done(res: dict) -> None:
            self.win.toast("补全结果: " + _dumps(res))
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
            self.show_empty()
        self._op("移出库", job, done)

    def remove_tag(self, tag: str) -> None:
        pid = self.paper_id

        def job() -> dict:
            return self.win.api.delete(paths.PAPER_TAGS.format(pid), name=tag)

        def done(_r: dict) -> None:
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
