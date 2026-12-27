"""文献库管理与外部引用维护。"""
import csv
import threading
from pathlib import Path

from PySide6 import QtCore, QtWidgets as W

from .. import paths
from . import workers
from .welcome import errors
from ...core import libraries


STATES = {
    "unchecked": "未检查",
    "available": "可用",
    "missing": "缺失",
    "changed": "内容变化",
    "unreadable": "无法读取",
}
EXTERNAL = "/api/v1/library/external"
RELOCATE = "/api/v1/library/relocate"
ROLE = QtCore.Qt.ItemDataRole.UserRole


class LibraryActions(W.QDialog):
    def __init__(self, api, parent=None):
        super().__init__(parent)
        self.api, self.tasks = api, workers.Tasks()
        self.relocated = False
        self.setWindowTitle("文献库管理")
        self.resize(940, 560)
        layout = W.QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(12)
        if getattr(parent, "data_root", None) is not None:
            location = W.QLabel()
            location.setTextFormat(QtCore.Qt.PlainText)
            location.setText(f"当前库    {parent.data_root}")
            location.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
            location.setWordWrap(True)
            layout.addWidget(location)
        layout.addWidget(W.QLabel("普通备份只包含数据库与托管附件。换机副本还会复制外部引用的附件。"))
        row = W.QHBoxLayout()
        layout.addLayout(row)
        self.actions = []
        for name, slot in (("创建备份", self.backup), ("导出换机副本…", self.portable),
                           ("切换已有库", self.switch),
                           ("新建或恢复…", self.choose_on_restart)):
            button = W.QPushButton(name)
            button.clicked.connect(slot)
            row.addWidget(button)
            self.actions.append(button)
        row.addStretch()
        layout.addWidget(W.QLabel("外部引用 · 未检查 ≠ 丢失。检查、重新定位和换机导出时会访问外部文件。"))
        self.filters = W.QWidget()
        fields = W.QHBoxLayout(self.filters)
        fields.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.filters)
        self.drive, self.kind, self.state = W.QComboBox(), W.QComboBox(), W.QComboBox()
        for combo, label in ((self.drive, "全部盘符和共享"), (self.kind, "全部类型"),
                             (self.state, "全部状态")):
            combo.addItem(label)
            fields.addWidget(combo)
        for key, label in STATES.items():
            self.state.addItem(label, key)
        self.search = W.QLineEdit()
        self.search.setPlaceholderText("搜索路径或论文编号")
        self.search.setClearButtonEnabled(True)
        fields.addWidget(self.search, 1)
        self.list = W.QTreeWidget()
        self.list.setHeaderLabels(["状态", "类型", "外部文件位置", "论文编号"])
        self.list.setColumnWidth(0, 100)
        self.list.setColumnWidth(1, 80)
        self.list.setRootIsDecorated(False)
        self.list.setUniformRowHeights(True)
        self.list.setAlternatingRowColors(True)
        self.list.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
        self.list.header().setStretchLastSection(False)
        self.list.header().setSectionResizeMode(2, W.QHeaderView.Stretch)
        self.list.setTextElideMode(QtCore.Qt.ElideMiddle)
        self.list.setColumnWidth(3, 130)
        layout.addWidget(self.list)
        for combo in (self.drive, self.kind, self.state):
            combo.currentIndexChanged.connect(self.filter_items)
        self.search.textChanged.connect(self.filter_items)
        self.count = W.QLabel()
        row = W.QHBoxLayout()
        layout.addLayout(row)
        row.addWidget(self.count)
        row.addStretch()
        self.scoped_buttons = []
        self.list.itemSelectionChanged.connect(self.update_scope)
        for name, slot in (("复制选中路径", self.copy_paths), ("导出当前列表", self.export_csv),
                           ("检查外部引用", self.check), ("重新定位", self.relocate)):
            button = W.QPushButton(name)
            button.clicked.connect(slot)
            row.addWidget(button)
            self.actions.append(button)
            if slot in (self.check, self.relocate):
                self.scoped_buttons.append((button, "检查" if slot == self.check else "重新定位"))
        self.cancel_check = W.QPushButton("停止检查")
        self.cancel_check.hide()
        self.cancel_check.clicked.connect(self.stop_check)
        self.stop_event = threading.Event()
        row.addWidget(self.cancel_check)
        self.status = W.QLabel()
        self.status.setTextFormat(QtCore.Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.reload()

    def run(self, fn, done, *, report=False):
        self.status.setText("正在处理，请保留此窗口…")
        controls = [*self.actions, self.filters, self.list]
        for widget in controls:
            widget.setEnabled(False)

        def result(r):
            self.cancel_check.hide()
            for widget in controls:
                widget.setEnabled(True)
            if isinstance(r, Exception):
                self.status.setText(str(r))
            elif not report and not r.get("ok"):
                self.status.setText(errors(r))
            else:
                done(r)
        self.tasks.start("文献库维护", fn, done=result, fail=result)

    def reject(self):
        if not self.tasks.running():
            super().reject()

    def backup(self):
        path = W.QFileDialog.getExistingDirectory(self, "选择备份保存位置")
        if path:
            self.run(lambda: self.api.post("/api/v1/library/backup", {"destination": path}, timeout=3600),
                     lambda r: self.status.setText("备份已完成  " + r["backup_dir"]))

    def portable(self):
        target = W.QFileDialog.getExistingDirectory(self, "选择保存换机副本的空目录")
        if not target:
            return
        endpoint = paths.LIBRARY_PORTABLE

        def finish(report):
            if report.get("ok") and report.get("verified"):
                self.status.setText(f"已复制并核验 {report['planned']} 个附件。"
                                    f"在新机器上选择“打开已有库”，打开整个目录 {target}")
            else:
                self.status.setText(report.get("message") or "换机导出失败。")
                self.portable_report(report)

        def preview(report):
            self.status.setText(report.get("message") or "请核对换机清单。")
            if not self.portable_report(report, preview=True):
                if report.get("ok"):
                    self.status.setText("已取消换机导出，未创建副本。")
                return
            params = dict(target=target, dry_run=False, plan_id=report["plan_id"])
            self.run(lambda: self.api.post(endpoint, params, timeout=3600), finish, report=True)
            self.status.setText("正在复制附件并独立校验副本，请保留此窗口…")

        self.run(lambda: self.api.post(endpoint, dict(target=target, dry_run=True, plan_id=""),
                                       timeout=3600), preview, report=True)
        self.status.setText("正在核验托管和外部附件，请保留此窗口…")

    def portable_report(self, report, *, preview=False):
        can_copy = preview and report.get("ok") and report.get("plan_id")
        box = W.QMessageBox(self)
        box.setWindowTitle("换机副本预检" if preview else "换机导出失败")
        box.setTextFormat(QtCore.Qt.PlainText)
        box.setText(report.get("message") or "请核对清单。")
        conflicts = report.get("errors", [])
        limit = 200
        lines = [str(e.get("message", e) if isinstance(e, dict) else e) for e in conflicts[:limit]]
        if len(conflicts) > limit:
            lines.insert(0, f"共 {len(conflicts)} 项问题，以下显示前 {limit} 项。")
        if can_copy:
            box.setInformativeText(
                f"目标目录  {report['target']}\n"
                f"共 {report['planned']} 个附件，其中 {report['external']} 个为外部引用。"
                f"附件合计 {report['bytes'] / 1024**2:,.2f} MiB，另需数据库空间。\n\n"
                "保留原库与原件。副本不含任务队列、旧客户端授权、本机配置或浏览器登录态。"
                "换机后请重新配置 API 密钥、授权客户端并登录浏览器。")
            items = report.get("items", [])
            if len(items) > limit:
                lines.append(f"以下显示前 {limit} 项，优先列出外部引用。全部附件均会复制和校验。")
                items = sorted(items, key=lambda i: not i["external"])[:limit]
            lines.extend(f"{i['source']} → {i['storage_rel']}\nSHA-256  {i['sha256']}"
                         for i in items)
            confirm = box.addButton("确认导出", W.QMessageBox.AcceptRole)
            cancel = box.addButton("取消", W.QMessageBox.RejectRole)
            box.setDefaultButton(cancel)
        else:
            box.setInformativeText("\n".join(lines[:3]))
            box.addButton("关闭", W.QMessageBox.RejectRole)
        if lines:
            box.setDetailedText("\n\n".join(lines))
        box.exec()
        return bool(can_copy and box.clickedButton() == confirm)

    def reload(self, message=""):
        def show(report):
            items = report["items"]
            self.list.clear()
            for combo, key in ((self.drive, "root"), (self.kind, "kind")):
                combo.blockSignals(True)
                while combo.count() > 1:
                    combo.removeItem(1)
                for value in sorted({item[key] for item in items}):
                    combo.addItem(value or "其他", value)
                combo.blockSignals(False)
            self.state.setCurrentIndex(0)
            self.search.clear()
            for item in items:
                papers = ", ".join(map(str, item["paper_ids"]))
                row = W.QTreeWidgetItem([STATES[item["status"]], item["kind"], item["path"], papers])
                row.setData(0, ROLE, item)
                row.setToolTip(2, item["path"])
                row.setToolTip(3, papers)
                self.list.addTopLevelItem(row)
            self.filter_items()
            self.status.setText(message or "已加载离线清单。")

        self.run(lambda: self.api.get(EXTERNAL, probe="false"), show)

    def rows(self):
        for index in range(self.list.topLevelItemCount()):
            yield self.list.topLevelItem(index)

    def filter_items(self):
        query = self.search.text().strip().casefold()
        filters = ((self.drive, "root"), (self.kind, "kind"), (self.state, "status"))
        blocker = QtCore.QSignalBlocker(self.list)
        self.visible = []
        for row in self.rows():
            item = row.data(0, ROLE)
            match = all(combo.currentIndex() == 0 or combo.currentData() == item[key]
                        for combo, key in filters)
            match = match and query in (row.text(2) + " " + row.text(3)).casefold()
            row.setHidden(not match)
            if match:
                self.visible.append(row)
            else:
                row.setSelected(False)
        blocker.unblock()
        self.count.setText(f"显示 {len(self.visible)} 项，共 {self.list.topLevelItemCount()} 项")
        self.update_scope()

    def update_scope(self):
        count = len(self.list.selectedItems())
        for button, label in self.scoped_buttons:
            button.setText(f"{label}选中项 ({count})" if count else label + "当前列表")

    def copy_paths(self):
        paths = [row.text(2) for row in self.visible if row.isSelected()]
        if paths:
            W.QApplication.clipboard().setText("\n".join(paths))
            self.status.setText(f"已复制 {len(paths)} 条路径。")
        else:
            self.status.setText("请先选择要复制的路径。")

    def export_csv(self):
        path, _ = W.QFileDialog.getSaveFileName(self, "导出当前列表", "外部引用.csv", "CSV (*.csv)")
        if not path:
            return
        rows = [[row.data(0, ROLE)["root"], *(row.text(i) for i in range(4))]
                for row in self.visible]

        def save():
            with open(path, "w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.writer(stream)
                writer.writerow(["盘符或共享", "状态", "类型", "外部文件位置", "论文编号"])
                writer.writerows(rows)
            return {"ok": True}

        self.run(save, lambda _: self.status.setText(f"已导出 {len(rows)} 项到 {path}"))

    def stop_check(self):
        self.stop_event.set()
        self.cancel_check.setEnabled(False)
        self.status.setText("正在完成当前一组检查，之后将停止。")

    def check(self):
        scope = [row for row in self.visible if row.isSelected()] or self.visible
        ids = [row.data(0, ROLE)["asset_id"] for row in scope]
        if not ids:
            self.status.setText("当前列表为空。")
            return

        self.stop_event.clear()
        self.cancel_check.setEnabled(True)
        self.cancel_check.show()

        def load():
            checked = []
            for offset in range(0, len(ids), 128):
                if self.stop_event.is_set():
                    break
                response = self.api.post(EXTERNAL + "/check",
                                         {"asset_ids": ids[offset:offset + 128]}, timeout=3600)
                if not response.get("ok"):
                    return response
                checked.extend(response["items"])
                workers.ui_post(self.status.setText, f"已核验 {len(checked)} / {len(ids)} 项")
            return {"ok": True, "items": checked}

        def show(report):
            checked = {item["asset_id"]: item for item in report["items"]}
            for row in self.visible:
                item = checked.get(row.data(0, ROLE)["asset_id"])
                if item:
                    row.setData(0, ROLE, item)
                    row.setText(0, STATES[item["status"]])
                    row.setText(2, item["path"])
                    row.setToolTip(2, item["path"])
                    row.setToolTip(0, item.get("error", ""))
            self.filter_items()
            label = "检查已停止" if self.stop_event.is_set() else "检查完成"
            counts = {k: 0 for k in STATES}
            for item in checked.values():
                counts[item["status"]] += 1
            summary = "，".join(f"{STATES[k]} {v}" for k, v in counts.items() if v)
            self.status.setText(f"{label}，共核验 {len(checked)} 项。{summary}")

        self.run(load, show)

    def relocate(self):
        if not self.visible:
            self.status.setText("当前列表为空。")
            return
        selected = [row for row in self.visible if row.isSelected()]
        scope = selected or self.visible
        source = (selected or scope)[0].text(2)
        dialog = W.QDialog(self)
        dialog.setWindowTitle("重新定位外部引用")
        form = W.QFormLayout(dialog)
        label = "选中" if selected else "当前列表中"
        form.addRow(W.QLabel(f"预览{label}的 {len(scope)} 项，仅处理原目录下的引用。"))
        old = W.QLineEdit(str(Path(source).parent))
        new = W.QLineEdit()
        browse = W.QPushButton("浏览…")

        def choose():
            path = W.QFileDialog.getExistingDirectory(dialog, "对应的新目录")
            if path:
                new.setText(path)

        browse.clicked.connect(choose)
        destination = W.QHBoxLayout()
        destination.addWidget(new)
        destination.addWidget(browse)
        form.addRow("原目录", old)
        form.addRow("新目录", destination)
        verified = W.QCheckBox("仅更新匹配的文件，跳过冲突项")
        form.addRow(verified)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Ok | W.QDialogButtonBox.Cancel)
        buttons.button(W.QDialogButtonBox.Ok).setText("预览")
        buttons.button(W.QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        dialog.resize(570, 180)
        if dialog.exec() != W.QDialog.Accepted:
            return
        if not old.text().strip() or not new.text().strip():
            self.status.setText("请填写原目录和新目录。")
            return
        params = {"old_root": old.text().strip(), "new_root": new.text().strip(),
                  "asset_ids": [row.data(0, ROLE)["asset_id"] for row in scope],
                  "verified_only": verified.isChecked(), "dry_run": True}
        self.run(lambda: self.api.post(RELOCATE, params, timeout=3600),
                 lambda report: self.preview(params, report), report=True)

    def preview(self, params, report):
        planned = report.get("planned", 0)
        can_apply = report["ok"] and planned > 0 and report.get("plan_id")
        self.status.setText(f"可更新 {planned} 项。" if can_apply else "无法提交此次重新定位。")
        if not self.show_report(report, can_apply):
            if can_apply:
                self.status.setText("已取消重新定位。")
            return
        commit = dict(params, plan_id=report["plan_id"], dry_run=False)

        def finish(result):
            if result["ok"]:
                self.relocated = True
                self.reload(f"已更新 {result['relocated']} 项。外部文件状态已重置为未检查。")
            else:
                self.status.setText("重新定位失败。")
                self.show_report(result, False)

        self.run(lambda: self.api.post(RELOCATE, commit, timeout=3600), finish, report=True)

    def show_report(self, report, can_apply):
        dialog = W.QDialog(self)
        dialog.setWindowTitle("重新定位预览")
        layout = W.QVBoxLayout(dialog)
        conflicts = report.get("errors", [])
        layout.addWidget(W.QLabel(f"匹配 {report.get('planned', 0)} 项，冲突 {len(conflicts)} 项。"
                                  "更新只修改引用路径，保留原文件。"))
        details = W.QPlainTextEdit()
        details.setReadOnly(True)
        lines = [report["message"]] if report.get("message") else []
        for item in conflicts:
            reason = item.get("error") or item.get("message", "无法核实文件")
            lines.append(f"冲突  {reason}\n{item.get('old_path', '')}\n→ {item.get('new_path', '')}")
        for item in report.get("items", []):
            if not item.get("error"):
                lines.append(f"{item['old_path']}\n→ {item['new_path']}")
        details.setPlainText("\n\n".join(lines) or "没有匹配的文件。")
        layout.addWidget(details)
        buttons = W.QDialogButtonBox(W.QDialogButtonBox.Cancel)
        buttons.button(W.QDialogButtonBox.Cancel).setText("取消" if can_apply else "关闭")
        buttons.rejected.connect(dialog.reject)
        if can_apply:
            confirm = buttons.addButton("确认更新", W.QDialogButtonBox.AcceptRole)
            confirm.setAutoDefault(False)
            buttons.accepted.connect(dialog.accept)
        layout.addWidget(buttons)
        dialog.resize(720, 420)
        accepted = dialog.exec() == W.QDialog.Accepted
        return can_apply and accepted

    def choose_on_restart(self):
        if W.QMessageBox.question(self, "下次启动选择文献库",
                "下次打开安装版时显示新建、打开和恢复选项。当前文献库会保留。继续吗？",
                W.QMessageBox.Yes | W.QMessageBox.Cancel, W.QMessageBox.Cancel) == W.QMessageBox.Yes:
            try:
                libraries.forget_selection()
                self.status.setText("已设置。请退出软件，再打开安装版选择文献库。")
            except OSError as exc:
                W.QMessageBox.warning(self, "未能更改启动选项", str(exc))

    def switch(self):
        path = W.QFileDialog.getExistingDirectory(self, "下次启动时打开的库")
        if path:
            def ready(r):
                libraries.remember(Path(path))
                self.status.setText(f"安装版已选中 {path}（{r['papers']} 篇）。请退出并重新打开。")
            self.run(lambda: libraries.inspect_library(path, integrity=True), ready)
