"""Native library picker. No write context before an explicit choice."""
from pathlib import Path
from PySide6 import QtCore as C, QtWidgets as W
from ...core import libraries
from . import theme, workers

_app = None


def application():
    global _app
    _app = W.QApplication.instance() or W.QApplication(["LiteratureHub"])
    _app.setApplicationName("LiteratureHub")
    theme.apply(_app)
    return _app


def errors(report):
    return "\n".join(str(x.get("message", x) if isinstance(x, dict) else x)
                     for x in report.get("errors", [])[:6]) or "请检查文献库及备份位置。"


def review(root, state, parent=None):
    application()
    if not state["ok"]:
        W.QMessageBox.warning(parent, "仅做了只读检查，未升级",
                              f"{root}\n{errors(state)}\n请保留原件，可从备份恢复到新目录。")
        return False
    if state.get("needs_migration"):
        msg = (f"{root}\n版本 {state['schema_version']}  ·  {state['papers']} 篇文献"
               f"  ·  {state['files']} 条文件记录\n将先备份数据库到 {root / 'backups'}，"
               "再升级此库。请先确认原始附件另有备份。")
        if W.QMessageBox.question(parent, "备份并升级文献库？", msg,
                W.QMessageBox.Yes | W.QMessageBox.Cancel, W.QMessageBox.Cancel) != W.QMessageBox.Yes:
            return False
        result = libraries.upgrade(root)
        if not result["ok"]:
            W.QMessageBox.warning(parent, "升级未完成", errors(result))
            return False
    return True


class Welcome(W.QDialog):
    def __init__(self, suggested):
        super().__init__()
        self.setWindowTitle("开始使用 LiteratureHub")
        self.resize(980, 670)
        self.root = None
        self.busy = False
        self.tasks = workers.Tasks()
        self.setStyleSheet("""
        QDialog{background:white;color:#162d3b}
        QWidget#nav{background:#142f40}
        QWidget#nav QLabel{color:#edf6fa}
        QWidget#nav QLabel#muted{color:#b3cbd8}
        QLabel{background:transparent;color:#173244;font-size:14px}
        QLabel#muted{color:#597187;font-size:13px}
        QLabel#title{font-size:23px;font-weight:700}
        QPushButton,QLineEdit,QRadioButton{min-height:36px;border:1px solid #dce6eb;
            border-radius:6px;background:white;color:#18384a;padding:2px 14px}
        QPushButton:hover,QRadioButton:checked{background:#f1faf7;border-color:#087568}
        QPushButton#primary{background:#076f65;color:white;font-weight:600;min-width:110px}
        QPushButton#navitem{background:transparent;color:#dbedf4;border:none;text-align:left}
        QPushButton#navitem:hover,QPushButton#navitem:focus{background:#24465a}
        QPushButton#navitem:checked{background:#10695f;color:white;font-weight:600}
        QRadioButton{padding:11px 12px;spacing:11px}
        """)
        box = W.QHBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        nav = W.QWidget()
        nav.setObjectName("nav")
        nav.setFixedWidth(235)
        left = W.QVBoxLayout(nav)
        left.setContentsMargins(22, 36, 22, 40)
        box.addWidget(nav)
        self.labels = ("新建文献库", "手动打开", "从备份恢复")
        brand = W.QHBoxLayout()
        mark = theme.label("Ⅲ", "brand-icon")
        mark.setAlignment(C.Qt.AlignmentFlag.AlignCenter)
        mark.setFixedSize(30, 30)
        mark.setStyleSheet("background:#096b62;color:white;border-radius:7px;font-size:21px;font-weight:700")
        brand.addWidget(mark)
        name = theme.label("LiteratureHub", "brand")
        name.setStyleSheet("font-size:19px;font-weight:700")
        brand.addWidget(name)
        brand.addStretch()
        left.addLayout(brand)
        left.addSpacing(34)
        left.addWidget(self.label("开始使用", "title"))
        left.addSpacing(12)
        self.local = W.QPushButton("本机文献库")
        self.local.setObjectName("navitem")
        self.local.setCheckable(True)
        self.local.setAutoExclusive(True)
        self.local.clicked.connect(self.show_libraries)
        left.addWidget(self.local)
        self.buttons = []
        for i, title in enumerate(self.labels):
            button = W.QPushButton(title)
            button.setObjectName("navitem")
            button.setCheckable(True)
            button.setAutoExclusive(True)
            button.clicked.connect(lambda checked, n=i: self.switch(n))
            left.addWidget(button)
            self.buttons.append(button)
        left.addStretch()
        left.addWidget(self.label("旧版文献库"))
        left.addWidget(self.label("建议创建升级副本，\n保留原库和所有附件。", "muted"))
        panel = W.QVBoxLayout()
        panel.setContentsMargins(32, 28, 30, 24)
        panel.setSpacing(12)
        box.addLayout(panel, 1)
        self.form = W.QWidget()
        right = W.QVBoxLayout(self.form)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(13)
        self.heading = self.label("", "title")
        self.desc = self.label("", "muted")
        panel.addWidget(self.heading)
        panel.addWidget(self.desc)
        from .library_picker import LibraryPicker
        self.picker = LibraryPicker(self.open_row, self.browse)
        self.finished.connect(lambda _: self.picker.cancel())
        panel.addWidget(self.picker, 1)
        panel.addWidget(self.form, 1)
        right.addSpacing(2)
        self.name_title = self.label("文献库名称")
        self.name = W.QLineEdit(suggested.name)
        right.addWidget(self.name_title)
        right.addWidget(self.name)
        self.location = self.label("存储位置")
        right.addWidget(self.location)
        row = W.QHBoxLayout()
        self.path = W.QLineEdit(str(suggested.parent))
        row.addWidget(self.path)
        change = W.QPushButton("更改位置")
        change.clicked.connect(lambda: self.pick(self.path))
        row.addWidget(change)
        right.addLayout(row)
        self.hint = self.label("", "muted")
        right.addWidget(self.hint)
        self.upgrade_copy = W.QPushButton("检查并创建升级副本…")
        self.upgrade_copy.clicked.connect(self.check_copy)
        right.addWidget(self.upgrade_copy)
        self.backup_title = self.label("备份目录（包含 manifest.json）")
        right.addWidget(self.backup_title)
        row = W.QHBoxLayout()
        self.backup = W.QLineEdit()
        self.pick_backup = W.QPushButton("选择备份")
        self.pick_backup.clicked.connect(lambda: self.pick(self.backup))
        row.addWidget(self.backup)
        row.addWidget(self.pick_backup)
        right.addLayout(row)
        self.copy_title = self.label("导入文件时")
        right.addWidget(self.copy_title)
        self.copy = W.QRadioButton("复制到文献库\n保留原文件。备份时包含已复制的附件。")
        self.link = W.QRadioButton("仅记录原位置\n移动原文件或换机后，可能需要重新定位。")
        self.copy.setChecked(True)
        right.addWidget(self.copy)
        right.addWidget(self.link)
        right.addStretch()
        row = W.QHBoxLayout()
        self.status = self.label("在线来源和 AI 可稍后在设置中配置。", "muted")
        row.addWidget(self.status, 1)
        self.go = W.QPushButton()
        self.go.setObjectName("primary")
        self.go.clicked.connect(self.submit)
        self.go.setDefault(True)
        row.addWidget(self.go)
        panel.addLayout(row)
        self.paths = [str(suggested.parent), str(suggested.parent), ""]
        self.mode = 0
        self.switch(0)

    @staticmethod
    def label(text, name=""):
        w = W.QLabel(text)
        w.setWordWrap(True)
        w.setObjectName(name)
        return w

    def pick(self, target):
        path = W.QFileDialog.getExistingDirectory(self, "选择目录", target.text())
        if path:
            target.setText(path)

    def show_libraries(self):
        if self.mode < 3:
            self.paths[self.mode] = self.path.text()
        self.mode = 3
        self.local.setChecked(True)
        self.heading.setText("本机文献库")
        self.desc.setText("点击文献库即可打开。查找过程只读，不会改动文献。")
        self.form.hide()
        self.go.hide()
        self.go.setDefault(False)
        self.picker.show()
        self.status.setText("未列出的文献库可通过「选择其他目录」打开。")
        self.picker.scan()

    def browse(self):
        directory = W.QFileDialog.getExistingDirectory(self, "选择文献库根目录", self.paths[1])
        if directory:
            self.switch(1)
            self.path.setText(directory)
            self.submit()

    def open_row(self, row):
        if self.busy:
            return
        self.path.setText(row["root"])
        if row["legacy"]:
            source = Path(row["root"])
            target = libraries.home() / "Libraries" / (source.name + " · 升级副本")
            number = 1
            while target.exists():
                number += 1
                target = target.with_name(f"{source.name} · 升级副本 {number}")
            self.plan_copy(source, target)
        else:
            self.submit()

    def switch(self, mode):
        if self.mode < 3:
            self.paths[self.mode] = self.path.text()
        self.mode = mode
        self.picker.cancel()
        self.picker.hide()
        self.form.show()
        self.go.show()
        self.go.setDefault(True)
        self.path.setText(self.paths[mode])
        self.status.setText("在线来源和 AI 可稍后在设置中配置。" if mode == 0 else "")
        self.buttons[mode].setChecked(True)
        self.heading.setText(self.labels[mode])
        self.desc.setText(("无需登录。导入、检索、阅读和导出引用都可以离线使用。",
                           "选择含有 data 文件夹的文献库根目录。",
                           "请保留原备份，选择新的空目录。外部链接可在库管理中重新定位。")[mode])
        self.location.setText(("存储位置", "文献库根目录", "恢复到新目录")[mode])
        self.hint.setText(("文献库与程序分开存放。更新或卸载程序时，文献库会保留。",
                           "先只读检查数据库和附件记录。升级前会询问你。",
                           "恢复后使用新的本机身份，需要重新授权外部客户端。")[mode])
        for w in (self.copy, self.link, self.copy_title, self.name, self.name_title):
            w.setVisible(mode == 0)
        for w in (self.backup_title, self.pick_backup, self.backup):
            w.setVisible(mode == 2)
        self.upgrade_copy.setVisible(mode == 1)
        self.go.setText(("创建并打开", "检查并打开", "验证并恢复")[mode])

    def reject(self):
        if not self.busy:
            super().reject()

    def library_path(self):
        if not self.path.text().strip():
            raise ValueError("请选择文献库位置")
        return Path(self.path.text().strip()).resolve()

    def start_task(self, message, operation, done):
        self.busy = True
        self.setEnabled(False)
        self.status.setText(message)
        self.tasks.start(message, operation, done=done, fail=self.fail)

    def ready(self):
        self.busy = False
        self.setEnabled(True)
        self.status.setText("")

    def check_copy(self):
        try:
            source = self.library_path()
            directory = W.QFileDialog.getExistingDirectory(
                self, "选择升级副本的空目录（不能覆盖原库）", str(source.parent))
            if not directory:
                return
            target = Path(directory).resolve()
            if target == source or source in target.parents:
                raise ValueError("请选择原库之外的空目录，不能覆盖原库。")
            self.plan_copy(source, target)
        except Exception as exc:
            self.fail(exc)

    def plan_copy(self, source, target):
        from ...migrations.recovery import recover_copy
        self.start_task("正在只读检查原库和附件…", lambda: recover_copy(source, target),
                        lambda report: self.review_copy(source, target, report))

    def review_copy(self, source, target, report):
        self.ready()
        try:
            from ...migrations.recovery import recover_copy
            if not report["ok"]:
                raise ValueError(errors(report))
            issues = report["issues"]
            integrity = report["integrity"]
            details = ["完整性检查\n" + "\n".join(integrity)] if integrity else []
            for item in issues:
                details.append(
                    f"文件 ID {item['id']}，文献 ID {item['paper_id']}\n{item['name']}\n"
                    f"记录大小 {item['expected_size']} 字节，磁盘大小 {item['actual_size']} 字节\n"
                    f"原 SHA-256  {item.get('expected_sha256') or '未记录'}\n"
                    f"磁盘 SHA-256  {item['sha256']}")
            dialog = W.QMessageBox(self)
            dialog.setWindowTitle("确认创建升级副本")
            dialog.setTextFormat(C.Qt.TextFormat.PlainText)
            dialog.setText(
                f"原库（不可覆盖）\n{source}\n\n升级副本\n{target}\n\n"
                f"{report['papers']} 篇文献，{report['files']} 条文件记录。"
                f"{report['external']} 条外部引用不会复制，"
                f"{report.get('missing_managed', 0)} 条托管文件记录缺少原件。\n"
                "副本会重建本机凭据，外部客户端需重新授权。\n"
                f"完整性异常 {len(integrity)} 项，文件差异 {len(issues)} 项。")
            if details:
                dialog.setDetailedText("\n\n".join(details))
            if issues:
                dialog.setInformativeText("请查看详细信息。确认即同意对全部差异文件采用磁盘内容。")
            confirm = dialog.addButton("确认并创建副本", W.QMessageBox.ButtonRole.AcceptRole)
            cancel = dialog.addButton(W.QMessageBox.StandardButton.Cancel)
            dialog.setDefaultButton(cancel)
            dialog.setEscapeButton(cancel)
            dialog.exec()
            if dialog.clickedButton() != confirm:
                return
            accepted = {item["id"]: item["sha256"] for item in issues}
            self.start_task("正在创建升级副本…",
                            lambda: recover_copy(source, target, apply=True,
                                                 plan_id=report["plan_id"], accept=accepted),
                            lambda result: self.finish_copy(target, result))
        except Exception as exc:
            self.fail(exc)

    def finish_copy(self, target, result):
        self.ready()
        if not result.get("ok"):
            self.fail(errors(result))
            return
        self.root = target
        self.accept()

    def submit(self):
        try:
            path = self.library_path()
            if self.mode == 0:
                name = self.name.text().strip()
                if not name or Path(name).name != name or name in (".", "..") or ":" in name:
                    raise ValueError("请输入有效的文献库名称")
                self.root = libraries.prepare(path / name, manage="copy" if self.copy.isChecked() else "reference")
                self.accept()
                return
            if self.mode == 2:
                from ...maintenance import restore_to_new
                if not (Path(self.backup.text()) / "manifest.json").is_file():
                    raise ValueError("请选择包含 manifest.json 的备份目录")
                if W.QMessageBox.question(self, "确认恢复", f"恢复到 {path}，撤销副本中的旧客户端并建立新身份？",
                        W.QMessageBox.Yes | W.QMessageBox.Cancel, W.QMessageBox.Cancel) != W.QMessageBox.Yes:
                    return
                operation = lambda backup=self.backup.text(): restore_to_new(backup, path)
            else:
                operation = lambda: libraries.inspect_library(path, integrity=True)
            self.start_task("正在校验，请稍候…", operation, lambda result: self.finish(path, result))
        except Exception as exc:
            self.fail(exc)

    def finish(self, path, result):
        self.ready()
        try:
            if not result.get("ok"):
                raise ValueError(errors(result))
            if self.mode == 2:
                libraries.prepare(path, restored=True)
            elif not review(path, result, self):
                return
            self.root = path
            self.accept()
        except Exception as exc:
            self.fail(exc)

    def fail(self, exc):
        self.busy = False
        self.setEnabled(True)
        self.status.setText("未打开文献库")
        W.QMessageBox.warning(self, "请检查文献库", str(exc))


def choose(suggested):
    application()
    dialog = Welcome(suggested)
    dialog.show_libraries()
    return dialog.root if dialog.exec() else None
