"""元数据人工确认队列(审核队列):低置信度字段由人 ✓确认 / ✎修改 / ✗拒绝,manual 留痕。"""
from __future__ import annotations

import json
from typing import Any, Callable

from PySide6 import QtGui, QtWidgets

from ... import paths
from ...api import friendly_error
from ...logic import texts
from .. import theme
from ..widgets import confirm, prompt
from .base import Dialog, card, clear, head, scroll_body, set_badge

_HINTS = {"authors": "多作者用 ; 分隔", "keywords": "多关键词用 , 分隔",
          "journal": "期刊名;学位论文可填 硕士/博士学位论文;会议文献可填会议名"}


def _short(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))[:40]


def _action_bar() -> tuple[QtWidgets.QFrame, QtWidgets.QHBoxLayout]:
    frame = QtWidgets.QFrame()
    frame.setObjectName("card")
    h = QtWidgets.QHBoxLayout(frame)
    h.setContentsMargins(8, 6, 8, 6)
    h.setSpacing(6)
    return frame, h


class ReviewDialog(Dialog):
    def __init__(self, win) -> None:
        super().__init__(win, "元数据人工确认队列", width=940, height=700)
        self.decisions: dict[int, dict[str, dict]] = {}     # paper_id -> {field: {action, value}}
        self._ids: list[int] = []
        self._save_buttons: dict[int, QtWidgets.QPushButton] = {}
        self._usage = ""
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(head("元数据人工确认队列", self.close))
        self.note = theme.label("加载中…", "hint", wrap=True)
        lay.addWidget(self.note)
        self.scroll, self.rows = scroll_body()
        lay.addWidget(self.scroll, 1)

    def pop_up(self) -> None:
        super().pop_up()
        self.load_queue()

    # ---- usage line (api_usage, shown above the queue) ----------------------
    def load_usage(self) -> None:
        def job() -> dict:
            return self.api.get(paths.USAGE)

        def done(u: dict) -> None:
            parts = " · ".join(f"{k} {v} 次" for k, v in (u.get("usage") or {}).items())
            els = u.get("elsevier") or {}
            self._usage = (f"API 用量:{parts or '0'} | Elsevier 配额 {els.get('weekly_quota')} 次/周"
                           f"({els.get('policy')})")
            self._heading()
        self.load("API 用量", job, done, lambda _e: None)

    def _heading(self) -> None:
        self.note.setText(
            f"{self._usage}\n待确认 {len(self._ids)} 项(置信度<0.75 或字段缺失;仅显示前 100)。"
            "操作: ✓确认=采纳当前值 · ✎修改=填新值 · ✗拒绝=清空该字段;"
            "\"在线补全此篇\"=按需触发 Crossref/OpenAlex(逐次记账)。"
            "所有决定以 manual(1.0) 留痕,永不被自动来源覆盖。")

    # ---- the queue ----------------------------------------------------------
    def load_queue(self) -> None:
        clear(self.rows)
        self.note.setText("加载中…")
        self._ids = []

        def job() -> dict:
            return self.api.get(paths.REVIEW_QUEUE, max_conf=0.75, limit=100)

        def done(q: dict) -> None:
            items = q.get("items") or []
            self._ids = [it["paper_id"] for it in items]
            self.load_usage()
            self._render(items)
            if not items:
                self.note.setText("队列已清空,全部元数据已确认。")

        def fail(e: Exception) -> None:
            self.note.setText("")
            self.win.toast(friendly_error(e, "审核队列加载失败"), True)
        self.load("审核队列", job, done, fail)

    def _render(self, items: list[dict]) -> None:
        self.decisions = {}
        self._save_buttons = {}
        bar, h = _action_bar()                     # ---- phase-4 batch actions
        self._mk(h, "整篇确认本页全部", self._confirm_page,
                 "按文献整篇确认:把本页显示各篇的低置信(<0.75)字段全部确认为 manual(采纳当前值)")
        self._mk(h, "按来源采纳(filename)", self._confirm_source,
                 "按来源批量采纳:把所有来源=filename 的字段确认为 manual(采纳当前值)")
        self._mk(h, "批量补全DOI(≤10次/分)", self._batch_doi,
                 "批量补全缺 DOI 文献(跳过中文标题;Crossref/OpenAlex,限速记账)")
        self.rows.insertWidget(self.rows.count() - 1, bar)
        for it in items:
            self._render_item(it)

    @staticmethod
    def _mk(row, text: str, slot: Callable, tip: str) -> None:
        b = theme.button(text, tip=tip)
        b.clicked.connect(lambda *_: slot(b))
        row.addWidget(b)

    def _after_change(self) -> None:
        self.load_queue()
        self.win.refresh_stats()
        self.win.refresh_papers()

    # ---- batch buttons --------------------------------------------------------
    def _confirm_page(self, btn) -> None:
        if not confirm(self, "把本页显示各篇的低置信(<0.75)字段全部确认为 manual(采纳当前值)。继续?"):
            return
        ids, btn = list(self._ids), btn
        btn.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.REVIEW_BATCH, {"mode": "papers", "paper_ids": ids})

        def done(r: dict) -> None:
            self.win.toast(f"批量确认 {r.get('fields_confirmed')} 个字段,"
                           f"涉及 {len(r.get('papers_touched') or [])} 篇")
            self._after_change()

        def fail(e: Exception) -> None:
            self.win.toast("批量确认失败: " + str(e), True)
            btn.setEnabled(True)
        self.load("批量确认", job, done, fail)

    def _confirm_source(self, btn) -> None:
        if not confirm(self, "把所有来源=filename 的字段确认为 manual(采纳当前值)。继续?"):
            return
        btn.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.REVIEW_BATCH, {"mode": "source", "sources": ["filename"]})

        def done(r: dict) -> None:
            self.win.toast(f"按来源确认 {r.get('fields_confirmed')} 个字段,"
                           f"涉及 {len(r.get('papers_touched') or [])} 篇")
            self._after_change()

        def fail(e: Exception) -> None:
            self.win.toast("失败: " + str(e), True)
            btn.setEnabled(True)
        self.load("按来源确认", job, done, fail)

    def _batch_doi(self, btn) -> None:
        n = prompt(self, "批量补全缺 DOI 文献(跳过中文标题;Crossref/OpenAlex,限速记账)。处理篇数(1-50):", "10")
        if not n:
            return
        try:
            limit = min(50, max(1, int(float(n))))
        except ValueError:
            limit = 10                        # the page: +n || 10
        btn.setEnabled(False)
        btn.setText("补全中(每篇间隔6秒)…")

        def job() -> dict:
            return self.api.post(paths.ENRICH_BATCH, {"limit": limit})

        def done(r: dict) -> None:
            self.win.toast(f"批量补全完成: 尝试 {r.get('attempted')},新增 DOI {r.get('new_dois')},"
                           f"剩余未处理 {r.get('remaining_unprocessed')}")
            self._after_change()

        def fail(e: Exception) -> None:
            self.win.toast("批量补全失败: " + str(e), True)
        self.load("批量补全DOI", job, done, fail)

    # ---- one paper -----------------------------------------------------------
    def _render_item(self, it: dict) -> None:
        pid = it["paper_id"]
        frame, v = card()
        v.setSpacing(4)
        title = QtWidgets.QLabel(it.get("title") or "")
        title.setWordWrap(True)
        font = QtGui.QFont(title.font())
        font.setBold(True)
        title.setFont(font)
        v.addWidget(title)
        v.addWidget(theme.label(
            f"{it.get('folder') or ''} · PDF{'✓' if it.get('pdf_status') == 'available' else '✗'}"
            f" MD{'✓' if it.get('md_status') == 'available' else '✗'}", "hint", wrap=True))
        fields = [{"field": w.get("field"),
                   "value": "; ".join(w["value"]) if isinstance(w.get("value"), list) else w.get("value"),
                   "meta": f"{w.get('source')} ({float(w.get('confidence') or 0):.2f})", "missing": False}
                  for w in it.get("weak_fields") or []]
        fields += [{"field": f, "value": "", "meta": "缺失", "missing": True}
                   for f in it.get("missing_fields") or []]
        for f in fields:
            v.addLayout(self._field_row(it, f))
        acts = QtWidgets.QHBoxLayout()
        enrich = theme.button("在线补全此篇", tip="按需逐篇触发 Crossref/OpenAlex 补全"
                                                "(调用计入 api_usage;Elsevier 不参与批量)")
        save = theme.button("保存本篇决定")
        save.setEnabled(False)
        acts.addWidget(enrich)
        acts.addStretch(1)
        acts.addWidget(save)
        v.addLayout(acts)
        self._save_buttons[pid] = save
        save.clicked.connect(lambda *_: self._save_paper(pid, frame))
        enrich.clicked.connect(lambda *_: self._enrich_one(enrich, pid))
        self.rows.insertWidget(self.rows.count() - 1, frame)

    def _field_row(self, it: dict, f: dict) -> QtWidgets.QHBoxLayout:
        pid = it["paper_id"]
        label = texts.FIELD_NAMES.get(f["field"], f["field"])
        row = QtWidgets.QHBoxLayout()
        row.addWidget(theme.label(label))
        row.addWidget(theme.label("(缺失)" if f["missing"] else str(f["value"])[:80], wrap=True), 1)
        row.addWidget(theme.label(f["meta"], "hint"))
        mark = theme.label("", "hint")
        b_ok, b_edit, b_no = theme.button("✓确认"), theme.button("✎修改"), theme.button("✗拒绝")
        b_ok.setEnabled(not f["missing"])
        by_action = {"confirm": b_ok, "edit": b_edit, "reject": b_no}

        def on(act: str) -> None:
            value = None
            if act == "edit":
                hint = _HINTS.get(f["field"])
                typed = prompt(self, f"新值({label}{';' + hint if hint else ''})",
                               "" if f["missing"] else str(f["value"]))
                if typed is None:
                    return
                value = typed
            self.decisions.setdefault(pid, {})[f["field"]] = {"action": act, "value": value}
            for b in by_action.values():
                set_badge(b, False)
            set_badge(by_action[act], True)
            mark.setText({"confirm": "→ 将确认", "edit": "→ 将修改"}.get(act, "→ 将清空"))
            self._save_buttons[pid].setEnabled(bool(self.decisions.get(pid)))

        b_ok.clicked.connect(lambda *_: on("confirm"))
        b_edit.clicked.connect(lambda *_: on("edit"))
        b_no.clicked.connect(lambda *_: on("reject"))
        for w in (b_ok, b_edit, b_no, mark):
            row.addWidget(w)
        return row

    def _save_paper(self, pid: int, frame: QtWidgets.QWidget) -> None:
        dec = self.decisions.get(pid) or {}
        body = [{"field": field, "action": d["action"], "value": d.get("value")} for field, d in dec.items()]
        if not body:
            return

        def job() -> dict:
            return self.api.post(paths.REVIEW.format(pid), body)

        def done(r: dict) -> None:
            self.win.toast(f"已保存 {len(r.get('applied') or [])} 条决定(manual 留痕)")
            frame.setVisible(False)                 # the card goes away, like el.remove()
            self.win.refresh_stats()
            self.win.refresh_papers()

        def fail(e: Exception) -> None:
            self.win.toast("保存失败: " + str(e), True)
        self.load("保存决定", job, done, fail)

    def _enrich_one(self, btn: QtWidgets.QPushButton, pid: int) -> None:
        btn.setEnabled(False)
        btn.setText("补全中…")

        def job() -> dict:
            return self.api.post(paths.ENRICH.format(pid))

        def done(r: dict) -> None:
            parts = " · ".join(f"{k}:{(v.get('status') or _short(v)) if isinstance(v, dict) else v}"
                               for k, v in r.items())
            self.win.toast(f"补全结果 {parts}(调用已记入 api_usage)")
            self.win.refresh_stats()
            self.win.refresh_papers()
            self.load_queue()            # refresh fields / confidences for this paper (and the usage)

        def fail(e: Exception) -> None:
            self.win.toast("补全失败: " + str(e), True)
            btn.setEnabled(True)
            btn.setText("在线补全此篇")
        self.load("在线补全", job, done, fail)
