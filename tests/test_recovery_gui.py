import os
import sys
import time
from types import SimpleNamespace

import pytest

from lithub.app import qtsetup

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
qtsetup.ensure()
from PySide6 import QtWidgets as W
from lithub.app.ui import welcome, workers


@pytest.fixture
def picker(tmp_path, monkeypatch):
    welcome.application()
    workers.reopen_bridge()
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    dialog = welcome.Welcome(source)
    assert dialog.upgrade_copy.isHidden()
    dialog.switch(1)
    dialog.path.setText(str(source))
    monkeypatch.setattr(W.QFileDialog, "getExistingDirectory", lambda *args: str(target))
    yield dialog, source, target
    dialog.close()


def run_check(dialog):
    dialog.upgrade_copy.click()
    deadline = time.monotonic() + 20
    while dialog.busy and time.monotonic() < deadline:
        W.QApplication.processEvents()
        time.sleep(0.01)
    assert not dialog.busy and dialog.isEnabled()


def test_review_cancel_then_accept_all(picker, monkeypatch):
    dialog, source, target = picker
    calls = []
    issues = [
        dict(id=i, paper_id=4, name=f"{i}.pdf", expected_size=20, actual_size=25, sha256=str(i) * 64)
        for i in (1, 2)
    ]

    def recover(src, dst, **options):
        calls.append((src, dst, options, workers.in_gui()))
        return dict(ok=True, papers=1, files=2, external=1, issues=issues,
                    integrity=["异常记录"], plan_id="plan")

    monkeypatch.setitem(sys.modules, "lithub.migrations.recovery", SimpleNamespace(recover_copy=recover))
    reviews = []

    def choose(box):
        reviews.append((box.text(), box.detailedText(), box.informativeText()))
        if len(reviews) == 1:
            box.defaultButton().click()
        else:
            next(b for b in box.buttons() if box.buttonRole(b) == W.QMessageBox.AcceptRole).click()

    monkeypatch.setattr(W.QMessageBox, "exec", choose)
    run_check(dialog)
    assert dialog.root is None
    assert calls == [(source, target, {}, False)]
    summary, details, prompt = reviews[0]
    assert str(source) in summary and str(target) in summary and "外部引用" in summary
    assert "异常记录" in details and "20 字节" in details and "25 字节" in details
    assert all(item["sha256"] in details for item in issues)
    assert "全部差异" in prompt
    run_check(dialog)
    assert calls[1:] == [(source, target, {}, False),
                         (source, target, dict(apply=True, plan_id="plan",
                                               accept={1: "1" * 64, 2: "2" * 64}), False)]
    assert dialog.root == target and dialog.result() == W.QDialog.Accepted


def test_failure_allows_retry(picker, monkeypatch):
    dialog, source, target = picker
    results = iter([
        dict(ok=False, errors=[{"message": "检查失败"}]),
        dict(ok=True, papers=1, files=1, external=0, issues=[], integrity=[], plan_id="plan"),
        dict(ok=False, errors=[{"message": "创建失败"}]),
    ])
    fake = SimpleNamespace(recover_copy=lambda *args, **options: next(results))
    monkeypatch.setitem(sys.modules, "lithub.migrations.recovery", fake)
    messages = []
    monkeypatch.setattr(W.QMessageBox, "warning", lambda parent, title, msg: messages.append(msg))
    monkeypatch.setattr(W.QMessageBox, "exec", lambda box: next(
        b for b in box.buttons() if box.buttonRole(b) == W.QMessageBox.AcceptRole).click())
    run_check(dialog)
    run_check(dialog)
    assert messages == ["检查失败", "创建失败"]
    assert dialog.root is None and dialog.upgrade_copy.isEnabled()


def test_picker_creates_openable_copy(picker, monkeypatch, tmp_path):
    from test_migrations import _seed_v1
    from lithub.core.bootstrap import bootstrap
    dialog, source, target = picker
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "user"))
    _seed_v1(source)
    warnings = []
    monkeypatch.setattr(W.QMessageBox, "warning", lambda parent, title, msg: warnings.append(msg))
    monkeypatch.setattr(W.QMessageBox, "exec", lambda box: next(
        b for b in box.buttons() if box.buttonRole(b) == W.QMessageBox.AcceptRole).click())
    run_check(dialog)
    assert not warnings and dialog.root == target, warnings
    ctx = bootstrap(target)
    try:
        assert ctx.owner and ctx.db.is_v2 and ctx.db.stats()["papers"] == 4
    finally:
        ctx.close()
