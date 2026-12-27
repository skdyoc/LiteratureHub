"""Offline quality checks against disposable libraries only."""
import json
from pathlib import Path
import sys
import threading
import time

import pytest

from lithub.asset_store import AssetStore, _io_path
from lithub.config import Config
from lithub.services.quality import inspect_library, pdf_health


def pdf(n=2, password=False):
    import pymupdf
    with pymupdf.open() as doc:
        for _ in range(n):
            doc.new_page()
        if password:
            return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="owner", user_pw="user")
        return doc.tobytes()


def attach(db, cfg, path, data, pid=None):
    pid = pid or db.upsert_paper(path.name)[0]
    _io_path(path.parent).mkdir(parents=True, exist_ok=True)
    _io_path(path).write_bytes(data)
    result = AssetStore(cfg, db).observe_file(
        paper_id=pid, kind=path.suffix[1:], path=path, rel_path=path.name, idempotency_key=path.name)
    return pid, result["asset_id"]


def test_coverage_and_current_pdf_are_independent(db, tmp_path):
    cfg = Config.load(tmp_path)
    empty = db.upsert_paper("empty")[0]
    bad, _ = attach(db, cfg, tmp_path / "short.pdf", pdf()[:-50])
    single, _ = attach(db, cfg, tmp_path / "single.pdf", pdf(1))
    indexed, _ = attach(db, cfg, tmp_path / "body.md", b"Body text")
    multi, _ = attach(db, cfg, tmp_path / "bad.pdf", b"not a pdf")
    _, good = attach(db, cfg, tmp_path / "good.pdf", pdf(), multi)
    unreadable, _ = attach(db, cfg, tmp_path / "broken.pdf", b"%PDF-1.4\nnot a pdf\n%%EOF")
    before = db._conn.total_changes
    assert pdf_health(db, cfg, empty)["status"] == "missing"
    assert pdf_health(db, cfg, multi)["asset_id"] == good
    report = inspect_library(db, cfg)
    assert db._conn.total_changes == before
    ids = report["paper_ids"]
    assert ids["indexed"] == [indexed]
    assert ids["no_attachments"] == [empty]
    assert ids["has_pdf"] == [bad, single, multi, unreadable]
    assert ids["readable"] == ids["convertible"] == [single, multi]
    assert ids["invalid"] == [bad, unreadable]
    assert single in ids["suspected_incomplete"] and multi in ids["review"]
    assert report["counts"]["missing_doi"] == report["total"] == 6
    item = next(i for i in report["items"] if i["paper_id"] == bad)
    assert item["integrity"] == "matched" and "截断" in item["reason"]
    assert len(next(i for i in report["items"] if i["paper_id"] == multi)["attachments"]) == 2


def test_encrypted_missing_unavailable_and_missing_dependency(db, tmp_path, monkeypatch):
    cfg = Config.load(tmp_path)
    path = tmp_path / "protected.pdf"
    pid, _ = attach(db, cfg, path, pdf(password=True))
    check = pdf_health(db, cfg, pid)
    assert check["status"] == "unchecked" and "密码" in check["reason"]
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    assert "组件" in pdf_health(db, cfg, pid)["reason"]
    path.unlink()
    assert pdf_health(db, cfg, pid)["status"] == "missing"

    def unavailable(*args):
        raise PermissionError()
    monkeypatch.setattr(AssetStore, "resolve_asset_path", unavailable)
    assert pdf_health(db, cfg, pid)["status"] == "unchecked"


def test_long_path_changed_readable_checked_once(db, tmp_path, monkeypatch):
    cfg = Config.load(tmp_path)
    path = tmp_path / ("a" * 120) / ("b" * 120) / "文章.pdf"
    pid, _ = attach(db, cfg, path, pdf())
    _io_path(path).write_bytes(pdf(3))
    assert pdf_health(db, cfg, pid)["integrity"] == "unchecked"
    original = Path.read_bytes
    calls = []

    def read(current):
        calls.append(current)
        return original(current)

    monkeypatch.setattr(Path, "read_bytes", read)
    report = inspect_library(db, cfg)
    assert calls == [_io_path(path)]
    assert report["paper_ids"]["changed"] == report["paper_ids"]["readable"] == [pid]
    assert report["items"][0]["pages"] == 3


def test_zero_pages_and_recovered_document(db, tmp_path):
    cfg = Config.load(tmp_path)
    zero = (b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF")
    pid, _ = attach(db, cfg, tmp_path / "zero.pdf", zero)
    check = pdf_health(db, cfg, pid)
    assert check["status"] == "invalid" and check["pages"] == 0
    damaged = pdf().split(b"startxref")[0] + b"startxref\n0\n%%EOF"
    path = tmp_path / "recovered.pdf"
    pid, _ = attach(db, cfg, path, damaged)
    check = pdf_health(db, cfg, pid, deep=True)
    assert check["status"] == "readable" and check["repaired"]
    assert path.read_bytes() == damaged


def test_dialog_background_filter_export_and_locate(db, tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from lithub.app import qtsetup
    qtsetup.ensure()
    from PySide6 import QtWidgets as W
    from lithub.app.ui import workers
    from lithub.app.ui.quality import QualityDialog
    app = W.QApplication.instance() or W.QApplication([])
    workers.reopen_bridge()
    cfg = Config.load(tmp_path)
    db.upsert_paper("empty")
    pid, _ = attach(db, cfg, tmp_path / "full.pdf", pdf())
    report = inspect_library(db, cfg)

    class Api:
        def post(self, endpoint, body):
            assert threading.current_thread() is not threading.main_thread()
            assert endpoint == "/api/v1/library/quality" and body == {"deep": True}
            return report

    dialog = QualityDialog(Api())
    end = time.monotonic() + 3
    while not dialog.report and time.monotonic() < end:
        app.processEvents()
        time.sleep(.005)
    assert dialog.table.topLevelItemCount() == 2
    dialog.filter.setCurrentIndex(dialog.filter.findData("readable"))
    assert dialog.table.topLevelItemCount() == 1
    target = tmp_path / "report.json"
    monkeypatch.setattr(W.QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    dialog.export_button.click()
    assert json.loads(target.read_text(encoding="utf-8")) == report
    result = []
    dialog.locate.connect(result.append)
    dialog.locate_button.click()
    assert result == [pid]


def test_quality_endpoint_is_owner_only_and_quick_skips_hash(client, tmp_path):
    from lithub import main
    pid, _ = attach(main.db, main.cfg, tmp_path / "checked.pdf", pdf())
    url = "/api/v1/library/quality"
    denied = client.post(url, json={}, headers={"Authorization": "Bearer wrong"})
    assert denied.status_code in (401, 403)
    quick = client.post(url, json={"deep": False}).json()
    assert quick["items"][0]["integrity"] == "unchecked"
    deep = client.post(url, json={"deep": True}).json()
    assert deep["paper_ids"]["readable"] == [pid]
    assert deep["items"][0]["integrity"] == "matched"
    assert deep == inspect_library(main.db, main.cfg)


def test_early_trailer_and_short_linearized_pdf_are_not_readable(db, tmp_path):
    cfg = Config.load(tmp_path)
    for name, data in (("stub.pdf", pdf() + b"x" * 1800),
                       ("linearized.pdf", pdf() + b"\n% /L 15565672 /Linearized 1\n")):
        pid, _ = attach(db, cfg, tmp_path / name, data)
        check = pdf_health(db, cfg, pid)
        assert check["status"] == "invalid" and "截断" in check["reason"]
