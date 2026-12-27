"""Smart rules on synthetic libraries only."""
from lithub.config import Config
from lithub.services import quality
from test_quality_232 import attach, pdf


def test_preview_and_edit(client):
    from lithub.main import db
    a = db.upsert_paper("a")[0]
    b = db.upsert_paper("b")[0]
    with db.tx() as c:
        c.execute("UPDATE papers SET year=2025, journal='Energy', doi='10.0000/abc' WHERE id=?", (a,))
        c.execute("UPDATE papers SET year=2024, journal='Energy' WHERE id=?", (b,))
    rules = [{"by": "journal", "value": "energy"}, {"by": "missing_doi", "value": True}]
    url = "/api/v1/groups"
    criteria = {"match": "all", "rules": rules}
    assert client.post(url + "/preview", json=criteria).json() == {"count": 1}
    assert client.get(url).json() == []
    gid = client.post(url, json={"name": "期刊", "kind": "smart", "criteria": criteria}).json()["group_id"]
    assert db.group_paper_ids(gid) == [b]
    criteria["match"] = "any"
    assert client.patch(f"{url}/{gid}", json={"criteria": criteria}).is_success
    assert set(db.group_paper_ids(gid)) == {a, b}
    for bad in [{"rules": []}, {"by": "year", "value": True}, {"by": "has_md", "value": "false"},
                {"match": "other", "rules": rules}, {"by": "group", "value": gid}]:
        assert client.patch(f"{url}/{gid}", json={"name": "禁止部分保存", "criteria": bad}).status_code == 422
    assert db.group_row(gid)["name"] == "期刊"
    assert set(db.group_paper_ids(gid)) == {a, b}


def test_smart_quality_snapshots(db, tmp_path, monkeypatch):
    db.smart_cfg = Config.load(tmp_path)
    path = tmp_path / "good.pdf"
    good, _ = attach(db, db.smart_cfg, path, pdf())
    bad, _ = attach(db, db.smart_cfg, tmp_path / "bad.pdf", b"broken")
    convertible = db.create_group("可转", "smart", {"by": "convertible", "value": True})
    review = db.create_group("复核", "smart", {"by": "review", "value": True})
    calls = []
    probe = quality._probe

    def trace(store, asset, deep):
        calls.append(asset["asset_id"])
        return probe(store, asset, deep)

    monkeypatch.setattr(quality, "_probe", trace)
    before = db._conn.total_changes
    assert all(g["count"] is None for g in db.list_groups())
    assert not calls
    assert db.group_paper_ids(convertible) == [good]
    assert db.group_paper_ids(review) == [bad]
    assert all(g["count"] == 1 for g in db.list_groups())
    assert len(calls) == 2
    path.write_bytes(b"broken too")
    assert db.group_paper_ids(convertible) == []
    assert len(calls) == 3
    assert set(db.group_paper_ids(review)) == {good, bad}
    assert db._conn.total_changes == before


def test_group_reference_tracks_membership(db):
    pid = db.upsert_paper("new")[0]
    source = db.create_group("来源")
    group = db.create_group("待补", "smart", {"match": "all", "rules": [
        {"by": "group", "value": source}, {"by": "missing_doi", "value": True}]})
    assert db.group_paper_ids(group) == []
    db.group_add_papers(source, [pid])
    assert db.group_paper_ids(group) == [pid]
    db.delete_group(source)
    assert db.group_paper_ids(group) == []
