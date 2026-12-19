"""知识库问答(基于全库 Markdown:FTS 检索 + AI;未配置密钥时后端如实报错)。"""
from __future__ import annotations

import html

from PySide6 import QtWidgets

from ... import paths
from ...api import friendly_error
from .. import theme
from .base import Dialog, head


class KbDialog(Dialog):
    def __init__(self, win) -> None:
        super().__init__(win, "知识库问答(全库 Markdown)", width=840, height=640)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(head("知识库问答(全库 Markdown)", self.close))
        row = QtWidgets.QHBoxLayout()
        self.question = QtWidgets.QLineEdit()
        self.question.setPlaceholderText("例如:哪些文献研究了跨声速激波/边界层干扰?")
        self.question.returnPressed.connect(self.ask)
        row.addWidget(self.question, 1)
        row.addWidget(theme.button("提问", slot=self.ask))
        lay.addLayout(row)
        self.note = theme.label("", "hint", wrap=True)
        lay.addWidget(self.note)
        self.answer = QtWidgets.QTextBrowser()
        self.answer.setOpenLinks(False)
        lay.addWidget(self.answer, 1)

    def pop_up(self) -> None:
        super().pop_up()
        self.load("AI 状态", lambda: self.api.get(paths.AI_STATUS), self._show_status)

    def _show_status(self, s: dict) -> None:
        stats = s.get("stats") or {}
        if s.get("configured"):
            self.note.setText(f"模型 {s.get('model')} @ {s.get('provider_host')} · "
                              f"提示词版本 {s.get('prompt_version')} · "
                              f"历史调用 {stats.get('runs', 0)} 次(失败 {stats.get('errors', 0)}) · {s.get('note') or ''}")
        else:
            self.note.setText(str(s.get("note") or ""))

    def ask(self) -> None:
        q = self.question.text().strip()
        if not q:
            return
        self.answer.setHtml("<i>检索知识库并生成回答中…</i>")

        def job() -> dict:
            return self.api.post(paths.AI_KB_ASK, {"question": q})

        def done(r: dict) -> None:
            if r.get("status") == "no_sources":
                self.answer.setHtml(f"<b>{html.escape(str(r.get('detail') or ''))}</b>")
                return
            srcs = r.get("sources") or []
            items = "".join(f"<li>{html.escape(str(s.get('title') or ''))} "
                            f"<span style='color:{theme.SUB}'>{html.escape(str(s.get('folder') or ''))}</span></li>"
                            for s in srcs)
            self.answer.setHtml(
                html.escape(str(r.get("content") or "")).replace("\n", "<br>")
                + f"<hr><b>检索命中来源(FTS top-{len(srcs)}):</b><ul>{items}</ul>")

        def fail(e: Exception) -> None:
            self.answer.setHtml("")
            self.win.toast(friendly_error(e, "知识库问答"), True)
        self.load("知识库问答", job, done, fail)
