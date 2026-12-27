"""Exercise release verification and state across attachment and library operations."""
import hashlib
import time

import pytest

from lithub.services import updates


@pytest.fixture
def package(tmp_path, monkeypatch):
    path = tmp_path / "LiteratureHub-Setup-2.10.1.exe"
    path.write_bytes(b"offline fixture")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  {path.name}\n", encoding="ascii")
    monkeypatch.setattr(updates, "_binary_version", lambda p: (2, 10, 1, 0))
    return path


def test_integrity_version_order_and_replacement(package):
    assert updates.verify_installer(package, "2.9.9")["state"] == "upgrade"
    assert updates.verify_installer(package, "3.0.0")["state"] == "downgrade"
    assert updates.verify_installer(package, "2.10.1")["state"] == "same"
    package.write_bytes(b"modified")
    with pytest.raises(ValueError, match="校验失败"):
        updates.verify_installer(package)


def test_refuse_missing_or_ambiguous_manifest(package):
    manifest = package.with_name("SHA256SUMS")
    manifest.write_bytes(manifest.read_bytes() * 2)
    with pytest.raises(ValueError, match="唯一"):
        updates.verify_installer(package)
    manifest.unlink()
    with pytest.raises(ValueError, match="SHA256SUMS"):
        updates.verify_installer(package)


@pytest.mark.skipif(updates.os.name != "nt", reason="Windows version resource")
def test_wrong_binary_version(package, monkeypatch):
    monkeypatch.setattr(updates, "_binary_version", lambda p: (2, 10, 0, 0))
    with pytest.raises(ValueError, match="版本"):
        updates.verify_installer(package)


def test_dialog_offline_verification(package, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from lithub.app import qtsetup
    qtsetup.ensure()
    from PySide6 import QtWidgets as W
    from lithub.app.ui import workers
    from lithub.app.ui.updates import UpdateDialog
    app = W.QApplication.instance() or W.QApplication([])
    workers.reopen_bridge()
    dialog = UpdateDialog()
    monkeypatch.setattr(W.QFileDialog, "getOpenFileName", lambda *args: (str(package), ""))
    dialog.show()
    dialog.pick.click()
    end = time.monotonic() + 4
    while not dialog.pick.isEnabled() and time.monotonic() < end:
        app.processEvents()
        time.sleep(.01)
    assert "校验通过" in dialog.summary.text() and "2.10.1" in dialog.title.text()
    assert package.read_bytes() == b"offline fixture"
    dialog.close()


def test_history_access_and_merge_undo(client):
    import pymupdf
    from lithub import main
    from lithub.asset_store import AssetStore
    db = main.db
    store = AssetStore(main.cfg, db)
    a, b = [db.upsert_paper(folder)[0] for folder in ("left", "right")]
    for pid in (a, b):
        db.set_field(pid, "title", "Same study", "manual", 1)
    with pymupdf.open() as doc:
        doc.new_page().insert_text((45, 70), "Experiment conditions")
        original = doc.tobytes()
        doc.new_page().insert_text((50, 70), "Second page")
        revised = doc.tobytes()
    store.upload_pdf(paper_id=b, filename="paper.pdf", data=original, idempotency_key="b1")
    route = f"/api/v1/papers/{b}/reading"
    digest = hashlib.sha256(original).hexdigest()
    assert client.get(route).json()["sha256"] == digest
    annotation = {"page": 1, "rect": [0, 0, 1, 1], "kind": "text", "note": "before"}
    r = client.post(route, json={"sha256": digest, "annotation": annotation})
    assert r.json()["annotations"][0]["quote"].strip() == "Experiment conditions"
    store.upload_pdf(paper_id=b, filename="paper2.pdf", data=revised, idempotency_key="b2")
    state = client.get(route).json()
    assert state["previous"][0]["note"] == "before" and not state["annotations"]
    url = route + "/versions/" + digest
    assert client.get(url).content == original
    assert client.get(url, headers={"Authorization": ""}).status_code in (401, 403)
    assert client.get(f"/api/v1/papers/{a}/reading/versions/{digest}").status_code == 404

    second = hashlib.sha256(revised).hexdigest()
    pos = {"page": 2, "offset": .22}
    assert client.post(route, json={"sha256": second, "position": pos}).json()["position"] == pos
    assert client.post(route, json={"sha256": second, "annotation": annotation}).status_code == 200
    mid = db.merge_papers(a, b)["merge_log_id"]
    kept = f"/api/v1/papers/{a}/reading"
    assert client.get(kept).json()["annotations"][0]["note"] == "before"
    assert client.post(kept, json={"sha256": second, "position": {"page": 1}}).status_code == 200
    db.undo_merge(mid)
    restored = client.get(route).json()
    assert restored["position"] == pos
    assert len(restored["annotations"]) == len(restored["previous"]) == 1
    assert not client.get(kept).json()["annotations"]
    assert not db._conn.execute("PRAGMA foreign_key_check").fetchall()
