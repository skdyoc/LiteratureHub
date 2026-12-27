"""Read the same durable tasks as the CLI. Closing this view never cancels work."""
import json
from collections import Counter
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


DISPOSITIONS = dict(downloaded="新增全文", existing="已有全文", blocked="未发起",
                    failed="失败", skipped="已跳过", cancelled="已取消")
STALL_SECONDS = 120


def timestamp(value):
    return datetime.fromisoformat((value or "").replace("Z", "+00:00"))


def retryable(it):
    return (it["status"] in RETRYABLE_ITEMS and it.get("outcome") != "skipped_by_user"
            and (it.get("result") or {}).get("disposition") not in {"skipped", "existing", "downloaded"})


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
        self.resize(1190, 745)
        self.setStyleSheet("""
        QDialog,QListWidget,QTextBrowser,QTreeWidget{background:white;color:#153143}
        QListWidget,QTextBrowser,QTreeWidget{border:1px solid #e2eaec;border-radius:6px;outline:none}
        QListWidget::item,QTreeWidget::item{padding:8px 5px;border-bottom:1px solid #eef2f3}
        QListWidget::item:selected,QTreeWidget::item:selected{background:#e6f5f0;color:#066e62}
        QHeaderView::section{background:#f6f9f9;color:#536877;padding:7px 5px;border:none}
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
        content = W.QWidget()
        column = W.QVBoxLayout(content)
        column.setContentsMargins(6, 0, 0, 0)
        filters = W.QHBoxLayout()
        self.item_filter = W.QComboBox()
        self.item_filter.setAccessibleName("筛选任务明细")
        for label, mode in (("全部项目", "all"), ("需人工处理", "manual"),
                            ("疑似停滞（2 分钟无进展）", "stalled"), ("有错误", "error")):
            self.item_filter.addItem(label, mode)
        filters.addWidget(self.item_filter)
        self.item_count = W.QLabel()
        filters.addWidget(self.item_count)
        filters.addStretch()
        self.retry_selected = theme.button("仅重试选中项", tip="按 Ctrl 或 Shift 多选，仅重试其中可重试的项目",
                                           slot=lambda: self.retry(selected=True))
        filters.addWidget(self.retry_selected)
        column.addLayout(filters)
        split = W.QSplitter(C.Qt.Vertical)
        split.setChildrenCollapsible(False)
        self.table = W.QTreeWidget()
        self.table.setRootIsDecorated(False)
        self.table.setUniformRowHeights(True)
        self.table.setSelectionMode(W.QAbstractItemView.ExtendedSelection)
        self.table.setAccessibleName("任务明细")
        self.table.setHeaderLabels(["文献 / 项目", "状态", "来源", "阶段", "耗时", "最近进展 / 下一步"])
        self.table.header().setStretchLastSection(False)
        self.table.header().setMinimumSectionSize(76)
        for i, width in enumerate((0, 95, 110, 126, 99, 0)):
            if width:
                self.table.setColumnWidth(i, width)
            else:
                self.table.header().setSectionResizeMode(i, W.QHeaderView.Stretch)
        split.addWidget(self.table)
        detail = W.QWidget()
        col = W.QVBoxLayout(detail)
        col.setContentsMargins(0, 0, 0, 0)
        commands = W.QHBoxLayout()
        commands.addWidget(theme.label("处理详情", "section-heading"))
        commands.addStretch()
        self.actions = {}
        for key, label in (("continue", "已验证，继续"), ("retry", "重新尝试本篇"), ("skip_paper", "跳过本篇")):
            b = theme.button(label, slot=lambda k=key: self.decide(k))
            commands.addWidget(b)
            self.actions[key] = b
        col.addLayout(commands)
        self.details = W.QTextBrowser()
        self.details.setAccessibleName("处理详情")
        col.addWidget(self.details)
        split.addWidget(detail)
        split.setSizes([340, 145])
        column.addWidget(split)
        pane.addWidget(content)
        pane.setSizes([220, 920])
        pane.setStretchFactor(1, 1)
        root.addWidget(pane, 1)
        self._rows = {}
        self.item_filter.currentIndexChanged.connect(lambda *_: self.render(self.task))
        self.table.itemSelectionChanged.connect(self.update_selection)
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
                    created = row.get("created_at") or ""
                    try:
                        created = timestamp(created).astimezone().strftime("%Y-%m-%d %H:%M")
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
            and any(retryable(it) for it in self.task.get("items", [])))
        self.update_selection()
        for button in self.actions.values():
            button.setEnabled(available)

    def selected_ids(self):
        return sorted(it["id"] for row in self.table.selectedItems()
                      if not row.isHidden() and retryable(it := row.data(0, C.Qt.UserRole)))

    def update_selection(self):
        count = len(self.selected_ids())
        self.retry_selected.setEnabled(self.retry_button.isEnabled() and count > 0)
        self.retry_selected.setText(f"仅重试选中项（{count}）" if count else "仅重试选中项")

    def render(self, task):
        same_task = bool(task) and self.task.get("id") == task.get("id")
        current = self.table.currentItem() if same_task else None
        scroll = self.table.verticalScrollBar().value() if same_task else 0
        self.task = task
        items = task.get("items", [])
        if task.get("status") == "cancelled":
            # Older plans left untouched batches queued even after cancellation.
            items = [dict(it, status="cancelled") if it["status"] in ACTIVE else it for it in items]
        good = sum(it["status"] == "succeeded"
                   and (it.get("result") or {}).get("disposition") not in {"existing", "skipped"}
                   and it.get("outcome") != "skipped_by_user" for it in items)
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
            if task["task_type"] == "acquire_plan":
                counts = Counter((it.get("result") or {}).get("disposition")
                                 for it in items if it["status"] not in ACTIVE)
                status += "".join(f" · {label} {counts[key]}" for key, label in DISPOSITIONS.items()
                                  if counts[key])
            self.summary.setText(f"任务 #{task['id']}   ·   {status}   ·   "
                                 f"已完成 {done}/{len(items)} 项   ·   本次成功 {good} 项")
        else:
            self.summary.setText("暂无符合条件的任务")
        self.bar.setValue(round(100 * done / max(1, len(items))))
        color = "#b36b19" if task.get("status") in FAILED else "#08776a"
        self.bar.setStyleSheet(f"QProgressBar::chunk {{background:{color};border-radius:3px}}")

        self._issues = []
        self._active_row = None
        mode = self.item_filter.currentData()
        visible = []
        with C.QSignalBlocker(self.table):
            if not same_task:
                self.table.clear()
                self._rows.clear()
            ids = {it["id"] for it in items}
            for key in self._rows.keys() - ids:
                row = self._rows.pop(key)
                self.table.takeTopLevelItem(self.table.indexOfTopLevelItem(row))
            for index, it in enumerate(items):
                row = self._rows.get(it["id"])
                if row is None:
                    row = self._rows[it["id"]] = W.QTreeWidgetItem()
                    self.table.insertTopLevelItem(index, row)
                elif self.table.indexOfTopLevelItem(row) != index:
                    self.table.takeTopLevelItem(self.table.indexOfTopLevelItem(row))
                    self.table.insertTopLevelItem(index, row)
                pending = bool(it.get("paper_id") and it["paper_id"] == self.pending.get("paper_id"))
                manual = pending or it["status"] == "awaiting_user" or bool(it.get("inspection_required"))
                error = it["status"] in FAILED or (it.get("result") or {}).get("disposition") in {"blocked", "failed"}
                stalled = self.is_stalled(it)
                matches = {"all": True, "manual": manual, "error": error, "stalled": stalled}[mode]
                if not matches and row.isSelected():
                    row.setSelected(False)
                hidden = not matches
                if row.isHidden() != hidden:
                    row.setHidden(hidden)
                if matches:
                    visible.append(row)
                    if manual or error or stalled:
                        self._issues.append(row)
                if pending or (self._active_row is None and it["status"] in {"running", "awaiting_user"}):
                    self._active_row = row
                values = self.columns(it, pending, stalled)
                for i, value in enumerate(values):
                    if row.text(i) != value:
                        row.setText(i, value)
                        row.setToolTip(i, value)
                ink = ("#ab3939" if error else "#a45a13" if manual or stalled
                       else "#187364" if it["status"] == "succeeded" else "#153143")
                if row.foreground(1).color().name() != ink:
                    row.setForeground(1, QtGui.QBrush(QtGui.QColor(ink)))
                if row.data(0, C.Qt.UserRole) != it:
                    row.setData(0, C.Qt.UserRole, it)
            keep = current is not None and current in visible
            if not keep:
                target = (self._active_row if self._active_row in visible else
                          self._issues[0] if self._issues else visible[0] if visible else None)
                self.table.setCurrentItem(target)
                if target:
                    self.table.scrollToItem(target)
            elif self.table.verticalScrollBar().value() != scroll:
                self.table.verticalScrollBar().setValue(scroll)
        self.item_count.setText(f"显示 {len(visible)} / {len(items)} 项")
        self.display_activity()
        self.update_actions()
        self.show_item(preserve_scroll=keep)

    @staticmethod
    def is_stalled(it):
        if it["status"] != "running":
            return False
        try:
            stamp = timestamp(it.get("updated_at") or it.get("started_at"))
            return (datetime.now(timezone.utc) - stamp).total_seconds() >= STALL_SECONDS
        except (ValueError, TypeError, OverflowError):
            return False

    def columns(self, it, pending, stalled):
        pid = it.get("paper_id")
        title = self.titles.get(pid) or (f"文献 #{pid}" if pid else it["item_key"])
        result = it.get("result") or {}
        history = result.get("history") or []
        last = history[-1] if history else {}
        disposition = result.get("disposition")
        status = STATUS.get(it["status"], it["status"])
        source = it.get("source") or last.get("source")
        info = self.stage(it) or self.stage(last)
        stage = status
        if pending:
            source, stage, status = "cdp", "等待人工验证", "等待验证"
            info = self.pending.get("reason") or "请在出版商浏览器完成验证"
        elif it["status"] == "queued":
            if self.task.get("task_type") == "acquire_plan" and (history or it.get("attempts")):
                stage = status = "待换源"
                chains = (self.task.get("params") or {}).get("chains") or []
                if source in chains and chains.index(source) + 1 < len(chains):
                    info = "下一步 " + self.source_name(chains[chains.index(source) + 1]) + (" · " + info if info else "")
            else:
                stage = "尚未开始"
        elif it["status"] == "running":
            source = it.get("source") or ("cdp" if self.task["task_type"] == "cdp_batch" else
                                          (self.task.get("state") or {}).get("source"))
            info = self.stage(it)
            stage = "浏览器处理中" if source == "cdp" else "处理中"
            if (it.get("outcome") or "").startswith("fetching: "):
                stage = "正在获取"
            if stalled:
                info = "疑似停滞 · 2 分钟无更新" + (" · " + info if info else "")
        elif it["status"] not in ACTIVE:
            status = DISPOSITIONS.get(disposition, status)
            if it.get("outcome") == "skipped_by_user":
                status = "已跳过"
            stage = status
            if (self.task.get("task_type") == "acquire_plan" and it.get("attempts") == 0
                    and disposition not in {"existing", "downloaded"}):
                stage = "未发起请求"
            elif disposition == "blocked" and it.get("attempts"):
                status = stage = "受阻"
            if (it.get("outcome") or "").startswith("fetching: "):
                info = "上次进展 · " + info
            elif disposition == "existing":
                info = it.get("reason") or "沿用已有附件"
        via = it.get("via")
        if via and via != source:
            info = " · ".join(filter(None, (via, info)))
        end = it.get("finished_at") or (self.task.get("finished_at") if it["status"] not in ACTIVE else None)
        elapsed = "—"
        if it.get("started_at") and (end or it["status"] in ACTIVE):
            elapsed = self.elapsed(it["started_at"], end)
        source_label = self.source_name(source) if source else "—"
        if source == "cdp" and it.get("attempts") == 0 and it["status"] not in {"running", "awaiting_user"} and not pending:
            source_label = "CDP 未启动"
        return [title, status, source_label, stage, elapsed, info or "—"]

    @staticmethod
    def source_name(name):
        return {"multisource": "多源下载", "multisource_module": "原模块",
                "cdp": "CDP 出版商浏览器"}.get(name, name or "准备中")

    @staticmethod
    def elapsed(start, end=None):
        try:
            until = timestamp(end) if end else datetime.now(timezone.utc)
            seconds = max(0, int((until - timestamp(start)).total_seconds()))
        except (ValueError, TypeError, OverflowError):
            return "时间未知"
        minutes, seconds = divmod(seconds, 60)
        return f"{minutes} 分 {seconds:02d} 秒" if minutes else f"{seconds} 秒"

    @staticmethod
    def stage(it):
        value = (it.get("outcome") or "").removeprefix("fetching: ")
        verification = "出版商要求验证" if it.get("source") == "cdp" else "镜像要求验证"
        label = {"verification_required": verification, "site_unreachable": "无法连接",
                 "downloaded": "PDF 已保存", "rejected": "未发起请求", "fetching": "正在请求",
                 "available": "全文可用", "skipped_by_user": "已跳过", "no_pdf": "未取得 PDF",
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
        stage = self.stage(it) or "正在准备下一步"
        if self.pending and self.pending.get("paper_id") == it.get("paper_id"):
            source, stage = self.source_name("cdp"), "等待人工验证"
        elif source == self.source_name("cdp") and not row:
            source = "计划来源 CDP"
        if task.get("cancel_requested"):
            stage = "停止中，等待当前请求结束 · " + stage
        title = f"#{it['paper_id']}  " if it.get("paper_id") else ""
        info = [source, title + stage]
        if it.get("updated_at"):
            info.append("此步骤已用 " + self.elapsed(it["updated_at"]))
        if task.get("started_at"):
            info.append("总耗时 " + self.elapsed(task["started_at"]))
        if state.get("next_source"):
            info.append(f"本组 {state.get('group_size', '?')} 篇，未取得的计划转交 " +
                        self.source_name(state["next_source"]))
        self.activity.setText("   ·   ".join(info))

    def focus_active(self):
        if self._active_row is not None:
            if self._active_row.isHidden():
                self.item_filter.setCurrentIndex(0)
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
        if row and row.text(2) != "—":
            lines.append(f"来源  {row.text(2)}    阶段  {row.text(3)}")
        if row and row.text(5) != "—" and not pending:
            lines.append(row.text(5))
        if row and row.text(4) != "—":
            lines.append("本篇耗时  " + row.text(4))
        for record in (it.get("result") or {}).get("history", []):
            line = " · ".join(str(record[key]) for key in ("source", "via", "outcome", "reason")
                              if record.get(key))
            if line and line not in lines:
                lines.append(line)
        if self.task.get("error_message"):
            lines.append(f"任务错误\n{self.task['error_message']}")
        if self.task.get("inspection_required") and not pending:
            lines.append("重试前请检查浏览器和待处理状态。")
        if not row and self.task.get("items"):
            lines.append("没有符合筛选条件的项目。")
        elif not row and self.task.get("result"):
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

    def retry(self, *, selected=False):
        button = self.retry_selected if selected else self.retry_button
        if not button.isEnabled():
            return
        tid = self.task["id"]
        check = bool(self.task.get("inspection_required"))
        ids = self.selected_ids() if selected else []
        scope = f"选中的 {len(ids)} 个可重试项" if selected else "全部可重试项（含筛选隐藏项）"
        prompt = f"为任务 #{tid} 的{scope}发起新任务？"
        if check:
            prompt += "\n\n请先检查浏览器和待处理状态，确认可以重新运行。"
        answer = W.QMessageBox.question(self, "重试失败项", prompt,
            W.QMessageBox.Yes | W.QMessageBox.No, W.QMessageBox.No)
        still_valid = (button.isEnabled() and self.task["id"] == tid
                       and (not selected or ids == self.selected_ids()))
        if answer == W.QMessageBox.Yes and still_valid and not (
                self.task.get("inspection_required") and not check):
            data = {"inspection_acknowledged": check}
            if selected:
                data["item_ids"] = ids
            self.send(f"{BASE}/{tid}/retry", data)

    def export(self):
        if self.export_button.isEnabled():
            task = self.task
            path, _ = W.QFileDialog.getSaveFileName(self, "导出任务记录", f"task-{task['id']}.json", "JSON (*.json)")
            if path:
                try:
                    Path(path).write_text(json.dumps(task, ensure_ascii=False, indent=2), encoding="utf-8")
                except OSError as exc:
                    self.error(exc)
