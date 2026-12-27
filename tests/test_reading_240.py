"""Disposable PDF files, test database and offscreen reader only."""
import hashlib
import os

import pytest

from lithub.asset_store import AssetStore
from lithub.config import Config
from lithub.services.reading import get_reading, save_reading


def document():
    import pymupdf

    with pymupdf.open() as doc:
        page = doc.new_page(width=300, height=400)
        page.insert_text((30, 60), "Test sample")
        page.insert_text((30, 200), "Excluded")
        page.set_rotation(90)
        doc.new_page(width=300, height=900)
        return doc.tobytes()


@pytest.fixture()
def paper(db, tmp_path):
    cfg = Config.load(tmp_path)
    path = tmp_path / "test.pdf"
    path.write_bytes(document())
    pid = db.upsert_paper("test")[0]
    AssetStore(cfg, db).observe_file(paper_id=pid, kind="pdf", path=path,
                                    rel_path=path.name, idempotency_key=path.name)
    return (db, cfg, pid), path


def test_reading_versions_and_rotation(paper):
    args, path = paper
    original = path.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    assert get_reading(*args)["annotations"] == []
    assert not args[0]._conn.execute("SELECT 1 FROM sqlite_master WHERE name='pdf_reading'").fetchone()
    note = dict(kind="text", page=1, rect=[.8, .05, .95, .5], note="原文")
    item = save_reading(*args, dict(sha256=digest, annotation=note))["annotations"][0]
    assert item["quote"] == "Test sample"
    assert item["rect"] == note["rect"]
    position = dict(page=2, offset=.45)
    save_reading(*args, dict(sha256=digest, position=position))
    assert path.read_bytes() == original
    path.write_bytes(document())
    state = get_reading(*args)
    assert state["annotations"] == [] and state["position"] is None
    assert state["previous"] == [item]
    with pytest.raises(ValueError):
        save_reading(*args, dict(sha256=digest, annotation=note))
    save_reading(*args, dict(sha256=state["sha256"], position=dict(page=1)))
    path.unlink()
    assert get_reading(*args)["previous"] == [item]
    path.write_bytes(original)
    assert get_reading(*args)["position"] == position


def test_invalid_input(paper):
    args, _ = paper
    digest = get_reading(*args)["sha256"]
    for change in (dict(page=True), dict(page=3), dict(kind="bad"), dict(rect=[0, 0, 1, 2]),
                   dict(rect=[.9, .1, .2, .2]), dict(rect=[0, 0, float("nan"), 1]),
                   dict(quote="invented"), dict(kind="text", page=2)):
        note = dict(kind="figure", page=1, rect=[0, 0, 1, 1])
        with pytest.raises(ValueError):
            save_reading(*args, dict(sha256=digest, annotation=note | change))
    with pytest.raises(ValueError):
        save_reading(*args, dict(sha256=digest, position=dict(page=1, offset=-1)))
    assert get_reading(*args)["annotations"] == []


def test_reader_reopen_and_jump(paper, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6 import QtWidgets, QtCore, QtTest
    from lithub.app.ui.pdf_view import PdfReader

    args, path = paper
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    writes = []

    class Api:
        def get(self, url, timeout):
            return get_reading(*args)

        def post(self, url, body, timeout):
            writes.append(body)
            return save_reading(*args, body)

    def opened():
        reader = PdfReader(path.read_bytes(), "test", api=Api(), paper_id=args[-1])
        reader.show()
        app.processEvents()
        return reader

    reader = opened()
    reader.close()
    assert not writes
    reader = opened()
    monkeypatch.setattr(QtWidgets.QInputDialog, "exec", lambda self: 1)
    reader._select("figure")
    target = reader.view.viewport()
    mouse = QtTest.QTest
    mouse.mousePress(target, QtCore.Qt.LeftButton, pos=QtCore.QPoint(100, 100))
    mouse.mouseMove(target, QtCore.QPoint(250, 220))
    mouse.mouseRelease(target, QtCore.Qt.LeftButton, pos=QtCore.QPoint(250, 220))
    assert len(reader._marks) == 1
    note = reader._reading["annotations"][0]
    assert note["kind"] == "figure"
    reader.go(1)
    reader.view.verticalScrollBar().setValue(300)
    assert not reader._marks
    reader.close()
    assert writes[-1]["position"]["page"] == 2
    reader = opened()
    assert reader._page == 1
    assert reader._position()["offset"] == pytest.approx(writes[-1]["position"]["offset"], abs=.001)
    reader._jump(note)
    assert reader._page == 0 and len(reader._marks) == 1
    reader.set_zoom(2)
    assert reader._marks[0].rect() == reader._area(note)
    reader.reject()
    assert writes[-1]["position"]["page"] == 1


def test_history_readonly_and_hash_checked(paper, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6 import QtWidgets
    from lithub.app.ui.pdf_view import PdfReader

    args, path = paper
    original = path.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    note = dict(page=2, rect=[.1, .8, .3, .9], kind="figure", note="旧版图表")
    save_reading(*args, dict(sha256=digest, annotation=note))
    path.write_bytes(document())
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    class Api:
        data = original

        def get(self, url, timeout):
            return get_reading(*args)

        def get_bytes(self, url, timeout):
            assert url.endswith("/versions/" + digest)
            return self.data

    warnings = []
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", lambda *a: warnings.append(a))
    reader = PdfReader(path.read_bytes(), "current", api=Api(), paper_id=args[-1])
    reader.show()
    app.processEvents()
    item = reader._reading["previous"][0]
    reader._jump(item)
    app.processEvents()
    child = reader.findChild(PdfReader)
    assert child and child._api is None and child._page == 1
    assert len(child._marks) == 1 and child.view.verticalScrollBar().value() > 0
    assert not warnings
    child.close()
    Api.data = path.read_bytes()
    reader._jump(item)
    assert warnings and "不匹配" in warnings[0][-1]
    reader.close()


def test_owner_route(client):
    import lithub.main as main
    from conftest import attach_readable_pdf

    pid = main.db.upsert_paper("owner")[0]
    attach_readable_pdf(main, pid)
    route = f"/api/v1/papers/{pid}/reading"
    state = client.get(route).json()
    request = dict(sha256=state["sha256"], position=dict(page=2, offset=.2))
    assert client.post(route, json=request).json()["position"] == request["position"]
    assert client.get(route, headers={"Authorization": ""}).status_code in (401, 403)
    assert client.post(route, headers={"Authorization": ""}, json=request).status_code in (401, 403)
    assert client.post(route, json=request | dict(sha256="bad")).status_code == 400
