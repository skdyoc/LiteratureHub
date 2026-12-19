"""重复文献处理:疑似同文合并(保留一篇)、同哈希文件标记副本、版本差异、最近合并的撤销。"""
from __future__ import annotations

from typing import Any, Callable

from PySide6 import QtWidgets

from ... import paths
from ...api import friendly_error
from .. import theme
from ..widgets import confirm
from .base import Dialog, card, clear, head, scroll_body, set_badge


def _head(p: dict) -> str:
    """One side of a pair: title + folder · year · DOI (the page's dpHead)."""
    return (f"{(p.get('title') or '(无标题)')[:70]}\n"
            f"{p.get('folder') or ''} · {p.get('year') if p.get('year') is not None else '?'} · "
            f"{p.get('doi') or '无DOI'}")


class DupsDialog(Dialog):
    def __init__(self, win) -> None:
        super().__init__(win, "重复文献处理", width=960, height=720)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(head("重复文献处理", self.close))
        self.note = theme.label("加载中…", "hint", wrap=True)
        lay.addWidget(self.note)
        self.scroll, self.rows = scroll_body()
        lay.addWidget(self.scroll, 1)

    def pop_up(self) -> None:
        super().pop_up()
        self.load_pairs()

    def load_pairs(self) -> None:
        self.note.setText("加载疑似重复对…")
        clear(self.rows)

        def job() -> dict:
            api = self.api
            return {
                "pairs": api.get(paths.DUP_PAPERS, min_score=0.65, limit=200),
                "files": api.get(paths.DUP_FILES, limit=100),
                "versions": api.get(paths.DUP_VERSIONS),
                "merges": api.get(paths.MERGES, limit=20),
            }

        def done(d: dict) -> None:
            self._render(d)

        def fail(e: Exception) -> None:
            self.note.setText("")
            self.win.toast(friendly_error(e, "重复数据加载失败"), True)
        self.load("重复数据", job, done, fail)

    def _render(self, d: dict) -> None:
        pairs, files, versions, merges = d["pairs"], d["files"], d["versions"], d["merges"]
        self.note.setText(
            f"疑似同文 {pairs.get('count')} 对(同DOI对已给保留建议,可一键批量);"
            "\"保留\"=数据库合并,不动磁盘,可撤销;"
            f"同哈希组 {files.get('count')};版本差异 {versions.get('count')} 篇。")

        # ---- batch actions
        bar, h = _bar()
        self._mk(h, "按建议批量合并(仅同DOI对)", self._auto_merge,
                 "仅处理 same_doi 对;每对走既有合并语义并写入 merge_log")
        self._mk(h, "同哈希:自动标记副本", self._auto_mark,
                 "每组保留一个规范文件,其余标记 duplicate(纯记账,不删文件,可回滚)")
        self._mk(h, "回滚全部副本标记", self._rollback, "将所有 duplicate 状态恢复为 indexed")
        self.rows.insertWidget(self.rows.count() - 1, bar)

        # ---- suspected pairs with suggestions
        for it in pairs.get("items") or []:
            self._pair(it)
        # ---- version conflicts
        if versions.get("count"):
            frame, v = card()
            v.addWidget(theme.label(f"同文献不同版本({versions.get('count')} 篇,建议正本已标 ★;"
                                    "可在下方同哈希/文件级标记副本)", "group-title", wrap=True))
            for item in (versions.get("items") or [])[:20]:
                lines = [(f"{'★' if x.get('suggested_primary') else '·'} {x.get('rel_path')} "
                          f"({x.get('size', 0) / 1e6:.1f}MB, {x.get('sha256')})")
                         for x in item.get("versions") or []]
                v.addWidget(theme.label(f"{(item.get('title') or item.get('folder') or '')[:60]}\n"
                                        + "\n".join(lines), wrap=True))
            self.rows.insertWidget(self.rows.count() - 1, frame)
        # ---- recent merges with undo
        if merges:
            frame, v = card()
            v.addWidget(theme.label("最近合并(可撤销)", "group-title"))
            for mg in merges:
                row = QtWidgets.QHBoxLayout()
                row.addWidget(theme.label(f"#{mg.get('id')} 保留 {(mg.get('kept_folder') or '')[:45]} ← "
                                          f"并入 {(mg.get('dropped_folder') or '')[:45]} "
                                          + ("[已撤销]" if mg.get("undone") else ""), wrap=True), 1)
                if not mg.get("undone"):
                    row.addWidget(theme.button("撤销", slot=lambda _m=mg: self._undo(_m)))
                v.addLayout(row)
            self.rows.insertWidget(self.rows.count() - 1, frame)

        # ---- same-hash file groups
        frame, v = card()
        v.addWidget(theme.label(f"同哈希文件组(字节级相同,前 {min(files.get('count', 0), 100)} 组)",
                                "group-title"))
        for g in (files.get("items") or [])[:30]:
            row = QtWidgets.QHBoxLayout()
            col = QtWidgets.QVBoxLayout()
            col.setSpacing(0)
            col.addWidget(theme.label(f"{g.get('size', 0) / 1e6:.1f}MB ×{len(g.get('files') or [])}", "hint"))
            names = [f"{f.get('folder')}/{f.get('rel_path')}" for f in (g.get('files') or [])[:3]]
            col.addWidget(theme.label("\n".join(names) + ("\n…" if len(g.get("files") or []) > 3 else ""),
                                      wrap=True))
            row.addLayout(col, 1)
            for f in g.get("files") or []:
                self._file_button(row, f)
            v.addLayout(row)
        self.rows.insertWidget(self.rows.count() - 1, frame)

    @staticmethod
    def _mk(row, text: str, slot: Callable, tip: str) -> None:
        b = theme.button(text, tip=tip)
        b.clicked.connect(lambda *_: slot(b))
        row.addWidget(b)

    # ---- batch buttons --------------------------------------------------------
    def _auto_merge(self, btn) -> None:
        if not confirm(self, "将按建议批量合并所有同DOI疑似对(可逐条撤销)。继续?"):
            return
        btn.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.DUP_AUTO_MERGE)

        def done(r: dict) -> None:
            self.win.toast(f"批量合并完成: {r.get('merged')} 对(非同DOI跳过 {r.get('skipped_non_doi')});"
                           f"错误 {len(r.get('errors') or [])}")
            self.load_pairs()
            self.win.refresh_stats()
            self.win.refresh_papers()

        def fail(e: Exception) -> None:
            self.win.toast("批量合并失败: " + str(e), True)
            btn.setEnabled(True)
        self.load("批量合并", job, done, fail)

    def _auto_mark(self, btn) -> None:
        if not confirm(self, "每组保留一个规范文件,其余标记 duplicate(纯记账,不删文件,可回滚)。继续?"):
            return
        btn.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.DUP_FILES_AUTO_MARK)

        def done(r: dict) -> None:
            self.win.toast(f"已标记 {r.get('files_marked')} 个副本文件"
                           f"(保留 {r.get('files_kept_indexed')} 组规范文件)")
            self.load_pairs()

        def fail(e: Exception) -> None:
            self.win.toast("自动标记失败: " + str(e), True)
            btn.setEnabled(True)
        self.load("自动标记", job, done, fail)

    def _rollback(self, _btn) -> None:
        if not confirm(self, "将所有 duplicate 状态恢复为 indexed。继续?"):
            return

        def job() -> dict:
            return self.api.post(paths.DUP_FILES_ROLLBACK)

        def done(r: dict) -> None:
            self.win.toast(f"已恢复 {r.get('files_restored')} 个文件状态")
            self.load_pairs()

        def fail(e: Exception) -> None:
            self.win.toast("回滚失败: " + str(e), True)
        self.load("回滚", job, done, fail)

    # ---- one pair -------------------------------------------------------------
    def _pair(self, it: dict) -> None:
        frame, v = card()
        sug = it.get("suggestion")
        v.addWidget(theme.label(f"相似度 {it.get('score')}{' · 同DOI' if it.get('same_doi') else ''}", "hint"))
        if sug:
            tag_row = QtWidgets.QHBoxLayout()           # the tag keeps its own width, at the left
            tag_row.addWidget(theme.tag(f"建议保留:{'上' if sug.get('keep') == 'a' else '下'}"
                                         f"({';'.join(sug.get('reasons') or [])})",
                                         tip=";".join(sug.get("reasons") or [])))
            tag_row.addStretch(1)
            v.addLayout(tag_row)
        for side in ("a", "b"):
            row = QtWidgets.QHBoxLayout()
            p = it[side]
            row.addWidget(theme.label(_head(p), wrap=True), 1)
            keep = theme.button("保留此篇")
            if sug and sug.get("keep") == side:
                set_badge(keep, True)
            keep.clicked.connect(lambda _checked=False, _s=side: self._merge(it, _s, frame, keep))
            row.addWidget(keep)
            v.addLayout(row)
        self.rows.insertWidget(self.rows.count() - 1, frame)

    def _merge(self, it: dict, side: str, frame: QtWidgets.QWidget, btn: QtWidgets.QPushButton) -> None:
        keep, drop = it[side], it["b" if side == "a" else "a"]
        if not confirm(self, f"确认保留「{(keep.get('title') or '')[:50]}」并合并另一篇?\n"
                              "(仅数据库合并,文件不动,可撤销)"):
            return
        btn.setEnabled(False)

        def job() -> dict:
            return self.api.post(paths.MERGE.format(keep["id"], drop["id"]))

        def done(r: dict) -> None:
            self.win.toast(f"合并完成:并入文件 {r.get('files_moved')} 个"
                           f"(同哈希跳过 {r.get('files_skipped_same_sha')}),"
                           f"补字段 {len(r.get('fields_filled') or [])} 个"
                           f"(merge_log#{r.get('merge_log_id')},可撤销)")
            frame.setVisible(False)
            self.win.refresh_stats()
            self.win.refresh_papers()

        def fail(e: Exception) -> None:
            self.win.toast("合并失败: " + str(e), True)
            btn.setEnabled(True)
        self.load("合并", job, done, fail)

    def _undo(self, mg: dict) -> None:
        if not confirm(self, f"撤销合并 #{mg.get('id')},恢复「{(mg.get('dropped_folder') or '')[:40]}」为独立文献?"):
            return

        def job() -> dict:
            return self.api.post(paths.MERGE_UNDO.format(mg["id"]))

        def done(r: dict) -> None:
            self.win.toast(f"已恢复独立文献:{(r.get('restored_folder') or '')[:50]}"
                           f"(新 id {r.get('restored_paper_id')})")
            self.load_pairs()
            self.win.refresh_stats()
            self.win.refresh_papers()

        def fail(e: Exception) -> None:
            self.win.toast("撤销失败: " + str(e), True)
        self.load("撤销合并", job, done, fail)

    # ---- one file in a same-hash group -----------------------------------------
    def _file_button(self, row, f: dict) -> None:
        btn = QtWidgets.QPushButton()
        btn.clicked.connect(lambda *_: self._toggle_file(f, btn))
        self._file_text(f, btn)
        row.addWidget(btn)

    @staticmethod
    def _file_text(f: dict, btn: QtWidgets.QPushButton) -> None:
        if f.get("status") == "duplicate":
            btn.setText(f"✓已标副本#{f.get('id')}")
            set_badge(btn, True)
        else:
            btn.setText(f"标副本#{f.get('id')}")
            set_badge(btn, False)

    def _toggle_file(self, f: dict, btn: QtWidgets.QPushButton) -> None:
        nxt = "indexed" if f.get("status") == "duplicate" else "duplicate"

        def job() -> dict:
            return self.api.post(paths.FILE_STATUS.format(f["id"]), {"status": nxt})

        def done(_r: dict) -> None:
            f["status"] = nxt
            self._file_text(f, btn)

        def fail(e: Exception) -> None:
            self.win.toast("标记失败: " + str(e), True)
        self.load("标记副本", job, done, fail)


def _bar() -> tuple[QtWidgets.QFrame, QtWidgets.QHBoxLayout]:
    frame = QtWidgets.QFrame()
    frame.setObjectName("card")
    h = QtWidgets.QHBoxLayout(frame)
    h.setContentsMargins(8, 6, 8, 6)
    h.setSpacing(6)
    return frame, h
