"""Read the same durable tasks as the CLI. Closing this view never cancels work."""
import json
from datetime import datetime, timezone
from pathlib import Path
from PySide6 import QtCore as C, QtGui, QtWidgets as W
from . import theme, workers
from .. import paths

STATUS = dict(queued="排队中", running="进行中", awaiting_user="等待验证", succeeded="已完成",
              partial="部分成功", failed="失败", interrupted="已中断", expired="已过期", cancelled="已取消")
TYPES = dict(acquire_plan="批量获取全文", acquire="下载全文", acquire_legacy="开放获取",
             cdp_batch="出版商网页", import_folder="导入目录", enrich_batch="补齐题录",
             convert_md="转换正文", merge="合并文献", merge_undo="撤销合并", index_rebuild="重建索引")
ACTIVE = {"queued", "running", "awaiting_user"}
BASE = "/api/v1/tasks"
FAILED = {"failed", "partial", "interrupted", "expired"}
RETRYABLE_TYPES = {"acquire_plan", "acquire", "convert_md", "cdp_batch", "acquire_legacy"}
RETRYABLE_ITEMS = {"failed", "interrupted", "cancelled", "expired", "queued"}


class TaskCenter(W.QDialog):
    def __init__(self, api, parent=None):
        super().__init__(parent)
        self.api, self.pool = api, workers.Tasks()
        self.task = {}
        self.titles = {}
        self.pending = {}
        self.bid = None
        self._loading = False
        self._acting = False
        self._revision = 0
        self._displayed_mode = None
        self._finished = False
        self.setWindowTitle("任务中心 · LiteratureHub")
        self.resize(1050, 660)
        self.setStyleSheet("""
        QDialog,QListWidget,QTextBrowser,QTreeWidget{background:white;color:#153143}
        QListWidget,QTextBrowser,QTreeWidget{border:1px solid #e2eaec;border-radius:6px;outline:none}
        QListWidget::item,QTreeWidget::item{padding:12px 6px;border-bottom:1px solid #eef2f3}
        QListWidget::item:selected,QTreeWidget::item:selected{background:#e6f5f0;color:#066e62}
        QHeaderView::section{background:#f6f9f9;color:#536877;padding:9px;border:none}
        QProgressBar{background:#e3eaed;border:0;border-radius:3px;max-height:6px}
        QProgressBar::chunk{background:#08776a;border-radius:3px}
        """)
        root = W.QVBoxLayout(self)
        root.setContentsMargins(24, 24, 24, 24)
        root.setSpacing(14)
        top = W.QHBoxLayout()
        title = W.QLabel("任务中心")
        title.setStyleSheet("font-size:23px;font-weight:700;color:#173244")
        top.addWidget(title)
        top.addStretch()
        self.filter = W.QComboBox()
        for label, mode in (("全部记录", "all"), ("需要处理", "attention"),
                            ("失败或中断", "failed"), ("待人工处理", "manual"),
                            ("正在运行", "active")):
            self.filter.addItem(label, mode)
        self.filter.setAccessibleName("筛选任务")
        self.filter.currentIndexChanged.connect(self.selection_changed)
        top.addWidget(self.filter)
        top.addWidget(theme.button("刷新", slot=self.refresh))
        self.export_button = theme.button("导出记录", slot=self.export)
        top.addWidget(self.export_button)
        root.addLayout(top)
        self.summary = W.QLabel("正在读取任务记录…")
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(C.Qt.PlainText)
        self.summary.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        controls = W.QHBoxLayout()
        controls.addWidget(self.summary, 1)
        self.next_issue = theme.button("下一项异常", tip="在当前任务中循环定位失败或待处理的文献", slot=self.locate_issue)
        controls.addWidget(self.next_issue)
        self.retry_button = theme.button("重试失败项", "primary", slot=self.retry)
        self.cancel_button = theme.button("停止任务", slot=self.cancel)
        controls.addWidget(self.retry_button)
        controls.addWidget(self.cancel_button)
        root.addLayout(controls)
        self.bar = W.QProgressBar()
        self.bar.setTextVisible(False)
        root.addWidget(self.bar)
        self.live = W.QWidget()
        line = W.QHBoxLayout(self.live)
        line.setContentsMargins(0, 0, 0, 0)
        self.activity = W.QLabel()
        self.activity.setAccessibleName("当前下载与等待时间")
        self.activity.setTextFormat(C.Qt.PlainText)
        self.activity.setWordWrap(True)
        self.activity.setTextInteractionFlags(C.Qt.TextSelectableByMouse)
        line.addWidget(self.activity, 1)
        self.locate_active = theme.button("定位当前篇", slot=self.focus_active)
        line.addWidget(self.locate_active)
        self.live.hide()
        root.addWidget(self.live)
        pane = W.QSplitter()
        pane.setChildrenCollapsible(False)
        self.list = W.QListWidget()
        self.list.setAccessibleName("任务列表")
        pane.addWidget(self.list)
        self.table = W.QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setAccessibleName("任务明细")
        self.table.setHeaderLabels(["文献 / 项目", "状态"])
        self.table.header().setStretchLastSection(False)
        self.table.header().setSectionResizeMode(0, W.QHeaderView.Stretch)
        self.table.setColumnWidth(1, 126)
        pane.addWidget(self.table)
        detail = W.QWidget()
        col = W.QVBoxLayout(detail)
        col.setContentsMargins(6, 0, 0, 0)
        col.addWidget(theme.label("处理详情", "section-heading"))
        self.details = W.QTextBrowser()
        self.details.setAccessibleName("处理详情")
        col.addWidget(self.details)
        self.actions = {}
        for key, label in (("continue", "已验证，继续"), ("retry", "重新尝试本篇"), ("skip_paper", "跳过本篇")):
            b = theme.button(label, slot=lambda k=key: self.decide(k))
            col.addWidget(b)
            self.actions[key] = b
        pane.addWidget(detail)
        pane.setSizes([220, 470, 310])
        root.addWidget(pane, 1)
        self.list.currentRowChanged.connect(self.selection_changed)
        for button in self.findChildren(W.QPushButton):
            button.setAutoDefault(False)
        self.table.currentItemChanged.connect(self.show_item)
        self.timer = C.QTimer(self)
        self.timer.setInterval(2200)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()
        self.finished.connect(self.finish)
        self.update_actions()
        self.show_item()
        self.refresh()

    def current_id(self):
        item = self.list.currentItem()
        return item.data(C.Qt.UserRole) if item else None

    def finish(self, *_):
        self._finished = True
        self.timer.stop()

    def selection_changed(self, *_):
        self.update_actions()
        self.refresh()

    @staticmethod
    def matches(row, mode):
        status = row["status"]
        manual = status == "awaiting_user" or bool(row.get("inspection_required"))
        return (mode == "all" or (mode == "attention" and (manual or status in FAILED))
                or (mode == "failed" and status in FAILED) or (mode == "manual" and manual)
                or (mode == "active" and status in ACTIVE))

    def refresh(self, *_):
        if self._loading or self._acting or self._finished:
            return
        self._loading = True
        chosen, mode = self.current_id(), self.filter.currentData()
        known_titles = set(self.titles)
        revision = self._revision

        def load():
            rows = self.api.get(BASE, limit=500)["tasks"]
            children = {i for r in rows if r["task_type"] == "acquire_plan"
                        for i in ((r.get("result") or {}).get("children")
                                  or (r.get("state") or {}).get("children") or [])}
            rows = [r for r in rows if r["id"] not in children and self.matches(r, mode)]
            tid = chosen if any(r["id"] == chosen for r in rows) else (rows[0]["id"] if rows else None)
            task = self.api.get(f"{BASE}/{tid}") if tid else {}
            titles = {}
            if any(it.get("paper_id") not in known_titles for it in task.get("items", [])
                   if it.get("paper_id")):
                titles = {p["id"]: p.get("title") or p.get("folder") for p in self.api.get(paths.PAPERS)}
            bid = None
            if task.get("task_type") == "cdp_batch":
                bid = task.get("legacy_job_id")
            elif (task.get("state") or {}).get("source") == "cdp":
                bid = task["state"].get("batch_id")
            pending = {}
            if bid and task.get("status") in ACTIVE:
                pending = self.api.get(paths.CDP_PROGRESS.format(bid)).get("pending") or {}
            return rows, task, titles, pending, bid

        def stale():
            return (revision != self._revision or mode != self.filter.currentData()
                    or chosen != self.current_id())

        def adopt(data):
            self._loading = False
            if self._finished:
                return
            if stale():
                self.refresh()
                return
            rows, task, titles, self.pending, self.bid = data
            self.titles.update(titles)
            scroll = self.list.verticalScrollBar().value() if mode == self._displayed_mode else 0
            with C.QSignalBlocker(self.list):
                self.list.clear()
                for row in rows:
                    title = TYPES.get(row["task_type"], row["task_type"])
                    status = STATUS.get(row["status"], row["status"])
                    if row.get("inspection_required") and row["status"] != "awaiting_user":
                        status += " · 需检查"
                    from datetime import datetime
                    created = row.get("created_at") or ""
                    try:
                        created = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
                    except ValueError:
                        created = created[:16].replace("T", " ")
                    item = W.QListWidgetItem(f"{title}   #{row['id']}\n{status}   {created}")
                    item.setData(C.Qt.UserRole, row["id"])
                    self.list.addItem(item)
                    if row["id"] == task.get("id"):
                        self.list.setCurrentItem(item)
                self.list.doItemsLayout()
                self.list.verticalScrollBar().setValue(scroll)
            self._displayed_mode = mode
            self.render(task)

        def fail(exc):
            self._loading = False
            if self._finished:
                return
            if stale():
                self.refresh()
            else:
                self.error(exc)

        self.pool.start("任务中心", load, done=adopt, fail=fail)

    def error(self, exc):
        self.summary.setText(f"任务操作失败  {exc}")

    def update_actions(self):
        available = (bool(self.task) and not self._acting
                     and self.task.get("id") == self.current_id()
                     and self._displayed_mode == self.filter.currentData())
        active = self.task.get("status") in ACTIVE
        self.next_issue.setEnabled(available and bool(getattr(self, "_issues", [])))
        self.export_button.setEnabled(available)
        self.cancel_button.setEnabled(available and active and not self.task.get("cancel_requested"))
        self.retry_button.setEnabled(available and not active
            and self.task.get("task_type") in RETRYABLE_TYPES
            and any(it["status"] in RETRYABLE_ITEMS and it.get("outcome") != "skipped_by_user"
                    for it in self.task.get("items", [])))
        for button in self.actions.values():
            button.setEnabled(available)

    def render(self, task):
        same_task = bool(task) and self.task.get("id") == task["id"]
        current = self.table.currentItem() if same_task else None
        keep = current.data(0, C.Qt.UserRole)["id"] if current else None
        scroll = self.table.verticalScrollBar().value() if same_task else 0
        self.task = task
        items = task.get("items", [])
        if task.get("status") == "cancelled":
            # Older plans left untouched batches queued even after cancellation.
            items = [dict(it, status="cancelled") if it["status"] in ACTIVE else it for it in items]
        good = sum(it["status"] == "succeeded" for it in items)
        done = sum(it["status"] not in ACTIVE for it in items)
        if task:
            status = STATUS.get(task["status"], task["status"])
            if task.get("cancel_requested") and task["status"] in ACTIVE:
                status = "正在停止"
            if task.get("task_type") == "acquire_plan" and task["status"] in ACTIVE:
                running = sum(it["status"] == "running" for it in items)
                waiting = sum(it["status"] == "queued" and bool(it.get("attempts")) for it in items)
                status += f" {running} 篇处理中" if running else ""
                if waiting:
                    status += f" · {waiting} 篇待换源"
                if (task.get("state") or {}).get("source") == "multisource":
                    status = "多源下载" + status.removeprefix("进行中")
            self.summary.setText(f"任务 #{task['id']}   ·   {status}   ·   "
                                 f"已完成 {done}/{len(items)} 项   ·   成功 {good} 项")
        else:
            self.summary.setText("暂无符合条件的任务")
        self.bar.setValue(round(100 * done / max(1, len(items))))
        color = "#b36b19" if task.get("status") in FAILED else "#08776a"
        self.bar.setStyleSheet(f"QProgressBar::chunk {{background:{color};border-radius:3px}}")

        self._issues = []
        self._active_row = None
        selected = pending = None
        with C.QSignalBlocker(self.table):
            self.table.clear()
            for it in items:
                pid = it.get("paper_id")
                label = self.titles.get(pid) or (f"文献 #{pid}" if pid else it["item_key"])
                status = STATUS.get(it["status"], it["status"])
                if it["status"] == "queued" and it.get("attempts") and task.get("task_type") == "acquire_plan":
                    status = "待换源"
                row = W.QTreeWidgetItem([label, status])
                if it["status"] in ("running", "awaiting_user"):
                    if self._active_row is None or it["status"] == "awaiting_user":
                        self._active_row = row
                    row.setToolTip(1, self.stage(it))
                if it["status"] in FAILED or it["status"] == "awaiting_user":
                    self._issues.append(row)
                    ink = "#ab3939" if it["status"] in FAILED else "#a45a13"
                    row.setForeground(1, QtGui.QBrush(QtGui.QColor(ink)))
                    row.setToolTip(1, it.get("reason") or status)
                elif it["status"] == "succeeded":
                    row.setForeground(1, QtGui.QBrush(QtGui.QColor("#187364")))
                row.setToolTip(0, label)
                row.setData(0, C.Qt.UserRole, it)
                self.table.addTopLevelItem(row)
                if it["id"] == keep:
                    selected = row
                if pid and self.pending.get("paper_id") == pid:
                    pending = row
            first_issue = self._issues[0] if self._issues else None
            target = selected or pending or self._active_row or first_issue or self.table.topLevelItem(0)
            if target:
                self.table.setCurrentItem(target)
            if same_task:
                self.table.doItemsLayout()
                self.table.verticalScrollBar().setValue(scroll)
            elif pending:
                self.table.scrollToItem(pending)
        self.display_activity()
        self.update_actions()
        self.show_item(preserve_scroll=same_task and keep is not None and selected is not None)

    @staticmethod
    def source_name(name):
        return {"multisource": "多源下载", "multisource_module": "原模块",
                "cdp": "CDP 出版商浏览器"}.get(name, name or "准备中")

    @staticmethod
    def elapsed(start, end=None):
        try:
            until = datetime.fromisoformat(end) if end else datetime.now(timezone.utc)
            seconds = max(0, int((until - datetime.fromisoformat(start)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return "时间未知"
        minutes, seconds = divmod(seconds, 60)
        return f"{minutes} 分 {seconds:02d} 秒" if minutes else f"{seconds} 秒"

    @staticmethod
    def stage(it):
        value = (it.get("outcome") or "").removeprefix("fetching: ")
        label = {"verification_required": "镜像要求验证", "site_unreachable": "无法连接",
                 "downloaded": "PDF 已保存", "rejected": "未发起请求", "fetching": "正在请求",
                 "multisource": "正在准备多源下载", "no_oa_version": "未取得全文"}.get(value, value)
        reason = it.get("reason")
        if reason == "no doi":
            reason = "缺少 DOI，请先补齐题录"
        return " · ".join(str(x) for x in (label, reason) if x)

    def display_activity(self):
        task = self.task
        active = task.get("status") in ACTIVE and task.get("task_type") in (
            "acquire", "acquire_plan", "cdp_batch", "acquire_legacy")
        self.live.setVisible(active)
        if not active:
            return
        state = task.get("state") or {}
        row = self._active_row
        self.locate_active.setEnabled(row is not None)
        it = row.data(0, C.Qt.UserRole) if row else {}
        source = self.source_name(it.get("source") or state.get("source") or state.get("chain")
                                  or ("cdp" if task["task_type"] == "cdp_batch" else None))
        stage = self.stage(it) or ("等待处理验证" if self.pending else "正在准备下一步")
        if task.get("cancel_requested"):
            stage = "停止中，等待当前请求结束 · " + stage
        title = f"#{it['paper_id']}  " if it.get("paper_id") else ""
        info = [source, title + stage]
        if it.get("updated_at"):
            info.append("此步骤已用 " + self.elapsed(it["updated_at"]))
        if task.get("started_at"):
            info.append("总耗时 " + self.elapsed(task["started_at"]))
        if state.get("next_source"):
            info.append(f"每组 {state.get('group_size', '?')} 篇，未取得的转交 " +
                        self.source_name(state["next_source"]))
        self.activity.setText("   ·   ".join(info))

    def focus_active(self):
        if self._active_row is not None:
            self.table.setCurrentItem(self._active_row)
            self.table.scrollToItem(self._active_row, W.QAbstractItemView.PositionAtCenter)

    def locate_issue(self):
        if not self.next_issue.isEnabled() or not self._issues:
            return
        current = self.table.indexOfTopLevelItem(self.table.currentItem())
        target = next((row for row in self._issues if self.table.indexOfTopLevelItem(row) > current),
                      self._issues[0])
        self.table.setCurrentItem(target)
        self.table.scrollToItem(target)

    def show_item(self, *_, preserve_scroll=False):
        row = self.table.currentItem()
        it = row.data(0, C.Qt.UserRole) if row else {}
        pending = self.pending if self.pending.get("paper_id") == it.get("paper_id") else {}
        for action, button in self.actions.items():
            button.setVisible(action in (pending.get("actions") or []))
        lines = [f"{row.text(0)}\n{row.text(1)}"] if row else []
        if pending:
            reason = pending.get("reason") or ""
            lines.append(f"请在出版商浏览器完成验证\n{reason}".rstrip())
        if it.get("source") and it.get("status") in ("running", "awaiting_user"):
            lines.append("当前来源  " + self.source_name(it["source"]))
        if it.get("outcome") or it.get("reason"):
            lines.append(self.stage(it))
        if it.get("started_at"):
            lines.append("本篇耗时  " + self.elapsed(it["started_at"], it.get("finished_at")))
        for record in (it.get("result") or {}).get("history", []):
            line = " · ".join(str(record[key]) for key in ("source", "via", "outcome", "reason")
                              if record.get(key))
            if line and line not in lines:
                lines.append(line)
        if self.task.get("error_message"):
            lines.append(f"任务错误\n{self.task['error_message']}")
        if self.task.get("inspection_required") and not pending:
            lines.append("重试前请检查浏览器和待处理状态。")
        if not row and self.task.get("result"):
            lines.append(json.dumps(self.task["result"], ensure_ascii=False, indent=2))
        text = "\n\n".join(lines) or "选择任务和文献，查看处理详情。"
        if text != self.details.toPlainText():
            scroll = self.details.verticalScrollBar().value() if preserve_scroll else 0
            self.details.setPlainText(text)
            self.details.verticalScrollBar().setValue(scroll)

    def send(self, endpoint, data):
        if self._acting or self._finished:
            return
        self._acting = True
        self._revision += 1
        self.update_actions()

        def finish(exc=None):
            self._acting = False
            if self._finished:
                return
            if exc is None:
                self.refresh()
            else:
                self.update_actions()
                self.error(exc)

        self.pool.start("任务操作", lambda: self.api.post(endpoint, data),
                        done=lambda _: finish(), fail=finish)

    def decide(self, action):
        button = self.actions[action]
        if self.bid and button.isEnabled() and not button.isHidden():
            self.send(paths.CDP_DECIDE.format(self.bid),
                      {"paper_id": self.pending["paper_id"], "action": action})

    def cancel(self):
        if not self.cancel_button.isEnabled():
            return
        tid = self.task["id"]
        answer = W.QMessageBox.question(self, "停止任务",
            f"停止任务 #{tid} 尚未完成的工作？已完成的结果会保留。",
            W.QMessageBox.Yes | W.QMessageBox.No, W.QMessageBox.No)
        if answer == W.QMessageBox.Yes and self.cancel_button.isEnabled() and self.task["id"] == tid:
            self.send(f"{BASE}/{tid}/cancel", {})

    def retry(self):
        if not self.retry_button.isEnabled():
            return
        tid = self.task["id"]
        check = bool(self.task.get("inspection_required"))
        prompt = f"为任务 #{tid} 的可重试项发起新任务？"
        if check:
            prompt += "\n\n请先检查浏览器和待处理状态，确认可以重新运行。"
        answer = W.QMessageBox.question(self, "重试失败项", prompt,
            W.QMessageBox.Yes | W.QMessageBox.No, W.QMessageBox.No)
        still_valid = self.retry_button.isEnabled() and self.task["id"] == tid
        if answer == W.QMessageBox.Yes and still_valid and not (
                self.task.get("inspection_required") and not check):
            self.send(f"{BASE}/{tid}/retry", {"inspection_acknowledged": check})

    def export(self):
        if self.export_button.isEnabled():
            task = self.task
            path, _ = W.QFileDialog.getSaveFileName(self, "导出任务记录", f"task-{task['id']}.json", "JSON (*.json)")
            if path:
                try:
                    Path(path).write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError as exc:
                    self.error(exc)
