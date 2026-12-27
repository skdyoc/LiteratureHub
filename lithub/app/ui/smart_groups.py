"""中文智能分组编辑器。预览走与列表相同的服务端规则。"""
from __future__ import annotations

from PySide6 import QtCore, QtWidgets as W
from shiboken6 import isValid

from .. import paths
from . import theme

FIELDS = {
    "year": "出版年份", "journal": "期刊全名", "tag": "标签", "kind": "文献类型",
    "query": "搜索词", "group": "属于分组", "has_pdf": "有 PDF", "has_md": "有 Markdown",
    "missing_doi": "待补 DOI", "convertible": "可转 Markdown", "review": "需复核",
}
PRESETS = {
    "待补 DOI": ("missing_doi", "尚未填写 DOI。"),
    "可转 Markdown": ("convertible", "至少一份 PDF 可读，且没有已索引的正文。"),
    "需复核": ("review", "PDF 异常、疑似缺页、文件变化，或正文索引异常。"),
}
KINDS = {"article": "期刊论文", "conference": "会议论文", "thesis": "学位论文", "other": "其他"}


def current_rules(win):
    f = win.filter
    items = [("year", f.year), ("tag", f.tag), ("group", f.group_id), ("query", win.query)]
    rules = [{"by": k, "value": v} for k, v in items if v]
    if f.nopdf:
        rules.append({"by": "has_pdf", "value": False})
    if f.nomd:
        rules.append({"by": "has_md", "value": False})
    if f.group == "recent":
        rules.append({"by": "recent", "value": win._recent_papers()})
    return rules


class Condition(W.QWidget):
    def __init__(self, dialog, rule):
        super().__init__()
        self.dialog = dialog
        self.row = W.QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.field = W.QComboBox()
        self.field.setAccessibleName("筛选字段")
        self.row.addWidget(self.field)
        for code, label in FIELDS.items():
            self.field.addItem(label, code)
        if rule.get("by") == "recent":
            self.field.addItem("最近阅读快照", "recent")
            self.recent = rule["value"]
        self.field.setCurrentIndex(max(0, self.field.findData(rule.get("by"))))
        self.remove = theme.button("移除", slot=lambda: dialog.remove(self))
        self.row.addWidget(self.remove)
        self.value = None
        self.reset(rule.get("value"))
        self.field.currentIndexChanged.connect(lambda: self.reset())

    def reset(self, initial=None):
        if self.value is not None:
            self.row.removeWidget(self.value)
            self.value.hide()
            self.value.deleteLater()
        by = self.field.currentData()
        if by == "query":
            box = W.QLineEdit()
            box.setPlaceholderText("题名、作者、DOI 或正文")
            box.setText(initial or "")
            box.textChanged.connect(self.dialog.invalidate)
        elif by in ("year", "tag", "journal"):
            box = W.QComboBox()
            box.setEditable(True)
            box.setInsertPolicy(W.QComboBox.InsertPolicy.NoInsert)
            box.addItems(self.dialog.options.get(by, []))
            box.setCurrentIndex(-1)
            box.lineEdit().setPlaceholderText({"year": "例如 2025", "tag": "输入完整标签名",
                                               "journal": "输入期刊全名"}[by])
            box.setEditText(str(initial or ""))
            box.editTextChanged.connect(self.dialog.invalidate)
        else:
            box = W.QComboBox()
            if by == "group":
                for g in self.dialog.win._groups:
                    if g["id"] != self.dialog.gid:
                        box.addItem(g["name"], g["id"])
                if initial and box.findData(initial) < 0:
                    box.addItem("来源分组已删除，请重新选择", None)
                    box.setCurrentIndex(box.count() - 1)
            elif by == "kind":
                for code, label in KINDS.items():
                    box.addItem(label, code)
                if initial and initial not in KINDS:
                    box.addItem(initial, initial)
            elif by == "recent":
                box.addItem(f"固定为保存时的 {len(self.recent)} 篇", self.recent)
            else:
                box.addItem("是", True)
                box.addItem("否", False)
            if initial is not None and box.findData(initial) >= 0:
                box.setCurrentIndex(box.findData(initial))
            box.currentIndexChanged.connect(self.dialog.invalidate)
        box.setAccessibleName("条件值")
        self.value = box
        self.row.insertWidget(1, box, 1)
        self.dialog.invalidate()

    def rule(self):
        by = self.field.currentData()
        if by in ("year", "tag", "journal", "query"):
            val = (self.value.text() if by == "query" else self.value.currentText()).strip()
            if by == "year":
                if not val.isdecimal() or len(val) > 4 or int(val) < 1:
                    raise ValueError("年份应为 1 到 9999 之间的整数")
                val = int(val)
            if not val:
                raise ValueError("请填写" + FIELDS[by])
        else:
            val = self.value.currentData()
            if val is None:
                raise ValueError("请选择有效的来源分组")
        return {"by": by, "value": val}


class SmartGroupDialog(W.QDialog):
    def __init__(self, win, group=None, current=False):
        super().__init__(win)
        self.win = win
        self.options = dict(getattr(win, "_smart_options", {}))
        self.options["journal"] = sorted({r["journal"] for r in win._rows if r.get("journal")})
        self.gid = (group or {}).get("id")
        self.setWindowTitle("编辑智能分组" if group else "新建智能分组")
        self.resize(540, 410)
        layout = W.QVBoxLayout(self)
        self.name = W.QLineEdit((group or {}).get("name", ""))
        self.name.setAccessibleName("分组名称")
        self.name.setPlaceholderText("分组名称")
        layout.addWidget(self.name)
        shortcuts = W.QHBoxLayout()
        layout.addLayout(shortcuts)
        self.use_current = theme.button("使用当前筛选", slot=self.load_current)
        self.use_current.setEnabled(bool(current_rules(win)) and
                                    (not group or self.gid != win.filter.group_id))
        shortcuts.addWidget(self.use_current)
        for label, (_, tip) in PRESETS.items():
            shortcuts.addWidget(theme.button(label, tip=tip, slot=lambda k=label: self.preset(k)))
        head = W.QHBoxLayout()
        layout.addLayout(head)
        self.mode = W.QComboBox()
        self.mode.addItem("满足全部条件", "all")
        self.mode.addItem("满足任一条件", "any")
        head.addWidget(self.mode)
        head.addStretch()
        head.addWidget(theme.button("添加条件", slot=self.add))
        scroll = W.QScrollArea()
        scroll.setWidgetResizable(True)
        body = W.QWidget()
        self.lines = W.QVBoxLayout(body)
        self.lines.setAlignment(QtCore.Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(body)
        layout.addWidget(scroll, 1)
        self.hint = theme.label("", "hint")
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        self.delay = QtCore.QTimer(self)
        self.delay.setSingleShot(True)
        self.delay.timeout.connect(self._auto_preview)
        self.feedback = theme.label("")
        self.feedback.setWordWrap(True)
        layout.addWidget(self.feedback)
        foot = W.QHBoxLayout()
        layout.addLayout(foot)
        self.preview_button = theme.button("预览数量", slot=self.preview)
        foot.addWidget(self.preview_button)
        foot.addStretch()
        foot.addWidget(theme.button("取消", slot=self.reject))
        foot.addWidget(theme.button("保存", "primary", slot=self.save))
        self.rows = []
        self.version = 0
        self.mode.currentIndexChanged.connect(self.invalidate)
        if current:
            self.load_current()
        else:
            criteria = (group or {}).get("criteria") or {}
            self.replace(criteria.get("rules", [criteria]), criteria.get("match", "all"))

    def invalidate(self):
        self.version += 1
        self.feedback.clear()
        self.delay.stop()
        fields = {r.field.currentData() for r in self.rows}
        notes = [tip for k, tip in PRESETS.values() if k in fields]
        if fields & {"review", "convertible"}:
            notes.append("预览或打开时检查 PDF，首次检查可能较慢。")
        self.hint.setText(" ".join(notes))
        if self.rows and not fields & {"review", "convertible", "group"}:
            self.delay.start(450)

    def _auto_preview(self):
        if self.isVisible() and self.preview_button.isEnabled():
            try:
                self.criteria()
            except ValueError:
                return
            self.preview()

    def replace(self, rules, match="all"):
        for row in self.rows[:]:
            self.remove(row)
        self.mode.setCurrentIndex(self.mode.findData(match))
        for rule in rules or [{}]:
            self.add(rule)

    def add(self, rule=None):
        row = Condition(self, rule or {})
        self.rows.append(row)
        self.lines.addWidget(row)
        self.invalidate()

    def remove(self, row):
        self.rows.remove(row)
        self.lines.removeWidget(row)
        row.hide()
        row.deleteLater()
        self.invalidate()

    def preset(self, label):
        if not self.name.text().strip() or self.name.text() in PRESETS:
            self.name.setText(label)
        self.replace([{"by": PRESETS[label][0], "value": True}])

    def load_current(self):
        rules = current_rules(self.win)
        self.replace(rules)
        if not rules:
            self.feedback.setText("当前未设置筛选，请选择条件。")
        elif not self.name.text().strip():
            self.name.setText(" · ".join(filter(None, [
                self.win.list_title.text() if self.win.filter.group != "all" else "", self.win.query])))

    def criteria(self):
        if not self.rows:
            raise ValueError("请至少添加一个条件")
        rules = [r.rule() for r in self.rows]
        return rules[0] if len(rules) == 1 else {"match": self.mode.currentData(), "rules": rules}

    def preview(self):
        self.delay.stop()
        try:
            criteria = self.criteria()
        except ValueError as exc:
            self.feedback.setText(str(exc))
            return
        version = self.version
        self.feedback.setText("正在统计…")
        self.preview_button.setEnabled(False)

        def finish(message):
            if isValid(self) and self.isVisible():
                self.preview_button.setEnabled(True)
                if version == self.version:
                    self.feedback.setText(message)
                elif not any(r.field.currentData() in ("review", "convertible", "group")
                             for r in self.rows):
                    self.delay.start(450)
        self.win.run("预览智能分组", lambda: self.win.api.post(paths.GROUP_PREVIEW, criteria),
                     done=lambda r: finish(f"匹配 {r['count']} 篇文献"),
                     fail=lambda e: finish(f"预览失败，{e}"))

    def save(self):
        try:
            if not self.name.text().strip():
                raise ValueError("请填写分组名称")
            self.body = {"name": self.name.text().strip(), "kind": "smart", "criteria": self.criteria()}
        except ValueError as exc:
            self.feedback.setText(str(exc))
            return
        self.accept()
