"""任务中心交互回归，使用假客户端与可控的工作队列。"""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from lithub.app import qtsetup

qtsetup.ensure()

from PySide6 import QtCore, QtWidgets

from lithub.app.ui import task_center


class DeferredTasks:
    def __init__(self):
        self.queue = []

    def start(self, _name, run, *, done, fail):
        self.queue.append((run, done))

    def complete(self):
        run, done = self.queue.pop(0)
        done(run())


class FakeApi:
    def __init__(self):
        self.posts = []
        self.tasks = {
            tid: dict(id=tid, status="succeeded", task_type="acquire",
                      created_at="2026-12-24T09:15:00", items=[])
            for tid in range(1, 50)
        }
        self.tasks[1].update(status="failed", error_message="任务错误摘要", items=[
            dict(id=i, item_key=f"文献 {i}", status="failed", outcome="no_pdf",
                 reason=f"文献 {i} 的下载失败原因",
                 result={"history": [{"source": "开放获取", "reason": "来源无全文"}]})
            for i in range(1, 50)
        ])
        self.tasks[2].update(status="awaiting_user")
        self.tasks[3].update(status="interrupted", inspection_required=True)

    def get(self, endpoint, **_):
        if endpoint == task_center.BASE:
            return {"tasks": list(self.tasks.values())}
        return self.tasks[int(endpoint.rsplit("/", 1)[1])]

    def post(self, endpoint, data):
        self.posts.append((endpoint, data))


@pytest.fixture
def dialog(monkeypatch):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    monkeypatch.setattr(task_center.workers, "Tasks", DeferredTasks)
    widget = task_center.TaskCenter(FakeApi())
    widget.timer.stop()
    widget.show()
    widget.pool.complete()
    app.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    app.processEvents()


def test_filters_follow_latest_selection_after_poll(dialog):
    dialog.refresh()
    dialog.filter.setCurrentIndex(dialog.filter.findData("failed"))
    assert not dialog.retry_button.isEnabled()
    dialog.filter.setCurrentIndex(dialog.filter.findData("manual"))
    dialog.pool.complete()
    dialog.pool.complete()
    assert [dialog.list.item(i).data(QtCore.Qt.UserRole)
            for i in range(dialog.list.count())] == [2, 3]
    assert dialog.current_id() == 2

    dialog.filter.setCurrentIndex(dialog.filter.findData("failed"))
    dialog.pool.complete()
    assert [dialog.list.item(i).data(QtCore.Qt.UserRole)
            for i in range(dialog.list.count())] == [1, 3]

def test_live_step_and_focus_follow_active_paper_without_stealing_selection(dialog):
    task = dict(id=710, task_type="acquire_plan", status="running",
                started_at="2026-01-01T00:00:00+00:00",
                state={"source": "multisource", "next_source": "cdp", "group_size": 3},
                items=[dict(id=11, item_key="11", paper_id=11, status="queued", attempts=1),
                       dict(id=21, item_key="21", paper_id=21, status="running",
                            updated_at="2026-01-01T00:00:00+00:00",
                            outcome="fetching: Sci-Hub 请求 1 · mirror.test")])
    dialog.render(task)
    assert dialog.live.isVisible()
    assert all(word in dialog.activity.text() for word in ("#21", "mirror.test", "CDP", "此步骤已用", "总耗时"))
    dialog.table.setCurrentItem(dialog.table.topLevelItem(0))
    dialog.render(task)
    assert dialog.table.currentItem() == dialog.table.topLevelItem(0)
    dialog.locate_active.click()
    assert dialog.table.currentItem() == dialog.table.topLevelItem(1)
    assert dialog.elapsed("2026-01-01T00:00:00+00:00", "2026-01-01T00:01:03+00:00") == "1 分 03 秒"
    dialog.render(dict(task, status="cancelled"))
    assert not dialog.live.isVisible()


def test_poll_keeps_selection_scroll_and_failure_details(dialog):
    dialog.table.setCurrentItem(dialog.table.topLevelItem(20))
    dialog.table.verticalScrollBar().setValue(15)
    dialog.list.verticalScrollBar().setValue(5)
    table_scroll = dialog.table.verticalScrollBar().value()
    list_scroll = dialog.list.verticalScrollBar().value()
    assert table_scroll and list_scroll

    dialog.refresh()
    dialog.pool.complete()
    QtWidgets.QApplication.processEvents()

    assert dialog.current_id() == 1
    assert dialog.table.currentItem().data(0, QtCore.Qt.UserRole)["id"] == 21
    assert dialog.table.verticalScrollBar().value() == table_scroll
    assert dialog.list.verticalScrollBar().value() == list_scroll
    details = dialog.details.toPlainText()
    assert "文献 21 的下载失败原因" in details
    assert "来源无全文" in details
    assert "任务错误摘要" in details


def test_locate_issue_skips_success_and_wraps_without_submitting(dialog):
    items = dialog.api.tasks[1]["items"]
    for item in items:
        item["status"] = "failed" if item["id"] in (8, 42) else "succeeded"
    dialog.refresh()
    dialog.pool.complete()
    for index in (7, 41, 7):
        dialog.next_issue.click()
        assert dialog.table.currentItem() == dialog.table.topLevelItem(index)
    assert not dialog.api.posts


def test_retry_and_stop_require_explicit_confirmation(dialog, monkeypatch):
    box = QtWidgets.QMessageBox
    prompts = []

    def reject(_parent, _title, text, _buttons, default):
        assert default == box.No
        prompts.append(text)
        return box.No

    monkeypatch.setattr(box, "question", reject)
    assert dialog.retry_button.isEnabled()
    dialog.retry_button.click()
    dialog.list.setCurrentRow(1)
    dialog.pool.complete()
    assert dialog.cancel_button.isEnabled()
    dialog.cancel_button.click()
    assert ["#1" in prompts[0], "#2" in prompts[1]] == [True, True]
    assert not dialog.pool.queue
    assert not dialog.api.posts

    monkeypatch.setattr(box, "question", lambda *_: box.Yes)
    dialog.cancel_button.click()
    dialog.cancel_button.click()
    assert not dialog.cancel_button.isEnabled()
    dialog.pool.complete()
    assert dialog.api.posts == [(f"{task_center.BASE}/2/cancel", {})]
