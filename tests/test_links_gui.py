"""外部引用管理窗口的离屏测试。"""
import csv
import os
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from lithub.app import qtsetup

qtsetup.ensure()
from PySide6 import QtWidgets as W
from lithub.app.ui.library_actions import LibraryActions


class Api:
    def __init__(self):
        self.calls = []
        self.items = [
            dict(asset_id=str(i), kind=kind, path=f"{root}\\论文\\{i}.{kind}", root=root,
                 status="unchecked", exists=None, paper_ids=[i])
            for i, root, kind in [(1, "D:", "pdf"), (2, "D:", "md"), (3, "E:", "pdf")]
        ]
        self.report = dict(ok=True, planned=2, errors=[], items=[], plan_id="plan")

    def get(self, path, **params):
        self.calls.append((path, params))
        return dict(ok=True, total=3, items=self.items)

    def post(self, path, body, **params):
        self.calls.append((path, body))
        if path.endswith("/check"):
            return dict(ok=True, total=1, items=[dict(self.items[0], status="missing", exists=False)])
        return self.report if body["dry_run"] else dict(ok=True, relocated=2)


def wait(window):
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        W.QApplication.processEvents()
        if not window.tasks.running() and window.list.isEnabled():
            return
    pytest.fail("后台请求未完成")


@pytest.fixture
def window():
    app = W.QApplication.instance() or W.QApplication([])
    from lithub.app.ui import workers
    workers.reopen_bridge()
    panel = LibraryActions(Api())
    wait(panel)
    yield panel
    panel.close()


def test_offline_filter_check_and_export(window, monkeypatch, tmp_path):
    assert window.api.calls == [("/api/v1/library/external", {"probe": "false"})]
    assert window.list.topLevelItem(0).text(0) == "未检查"
    window.drive.setCurrentText("D:")
    window.kind.setCurrentText("pdf")
    window.search.setText("论文")
    window.list.topLevelItem(0).setSelected(True)
    window.kind.setCurrentIndex(0)
    window.check()
    wait(window)
    assert window.api.calls[-1] == ("/api/v1/library/external/check", {"asset_ids": ["1"]})
    window.state.setCurrentText("缺失")
    path = tmp_path / "list.csv"
    monkeypatch.setattr(W.QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    window.export_csv()
    wait(window)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        assert list(csv.DictReader(stream)) == [
            {"盘符或共享": "D:", "状态": "缺失", "类型": "pdf",
             "外部文件位置": "D:\\论文\\1.pdf", "论文编号": "1"}]


@pytest.mark.parametrize("conflict", [False, True])
def test_relocate(window, monkeypatch, conflict):
    window.drive.setCurrentText("D:")
    window.list.topLevelItem(0).setSelected(True)
    if conflict:
        window.api.report.update(ok=False, errors=[
            dict(error="内容不一致", old_path="D:\\论文\\1.pdf", new_path="F:\\1.pdf")])
    seen = []

    def dialog(box):
        if box.windowTitle() == "重新定位外部引用":
            box.findChildren(W.QLineEdit)[1].setText("F:\\")
            box.findChild(W.QCheckBox).setChecked(not conflict)
        else:
            seen.append(box.findChild(W.QPlainTextEdit).toPlainText())
            buttons = box.findChild(W.QDialogButtonBox)
            assert len(buttons.buttons()) == (1 if conflict else 2)
        return W.QDialog.Accepted

    monkeypatch.setattr(W.QDialog, "exec", dialog)
    window.relocate()
    wait(window)
    assert window.api.calls[1] == ("/api/v1/library/relocate", {
        "old_root": "D:\\论文", "new_root": "F:\\", "asset_ids": ["1"],
        "verified_only": not conflict, "dry_run": True})
    if conflict:
        assert len(window.api.calls) == 2
        assert all(value in seen[0] for value in ("内容不一致", "D:\\论文\\1.pdf", "F:\\1.pdf"))
    else:
        assert window.api.calls[2][1] == dict(window.api.calls[1][1], plan_id="plan", dry_run=False)
        assert window.api.calls[3:] == window.api.calls[:1]
