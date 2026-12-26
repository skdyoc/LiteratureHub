"""Publisher-keyed gate: one supplier = ONE confirmation per batch, even
when its article host, pdf-asset host and watermark host all differ.

2.0-b2: gate state lives in the persistent CDP task (tasks.state_json['cdp'])
and decisions are persisted through the same service the HTTP endpoint uses.
"""
import threading

import pytest

from lithub.main import _cdp_gate


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """Gate tests must not touch the real library or leave an active CDP task."""
    import lithub.main as m
    from conftest import open_test_db
    from lithub.migrations import create_v1_database, migrate_database
    from lithub.task_manager import TaskManager
    db_path = tmp_path / "gate.db"
    create_v1_database(db_path)
    assert migrate_database(db_path, root=tmp_path)["ok"]
    d = open_test_db(db_path, root=tmp_path)
    monkeypatch.setattr(m, "db", d)
    manager = TaskManager(cfg=None, db=d, root=tmp_path,
                          boot_id="gate-test-boot")
    monkeypatch.setattr(m, "_task_manager", lambda: manager)
    # never write into the REAL data/cdp_batch_errors.log
    monkeypatch.setattr(m, "_append_batch_log", lambda *a, **k: None)
    yield d
    try:
        from lithub.services import tasks as ts
        for t in ts.list_active_tasks(d, task_type="cdp_batch"):
            ts.finish_task(d, t["id"], "cancelled", cancelled=True)
    except Exception:
        pass
    d.close()


def _fresh_batch(paper_ids=(0, 1), *, current=None, paper_row=None,
                 confirmed=None, items_state=None):
    """Create a running CDP task with the real state factory and return
    (task_id, state_dict)."""
    import lithub.main as m
    from lithub.services import tasks as ts
    state = m._new_cdp_state(list(paper_ids))
    state["current"] = paper_ids[0] if current is None else current
    if confirmed:
        state["confirmed_domains"] = set(confirmed)
    if items_state:
        state["items"].update(items_state)
    items = []
    for p in paper_ids:
        it = {"item_key": str(p), "item_type": "paper"}
        if paper_row is not None and int(p) == int(paper_row):
            it["paper_id"] = int(p)
        items.append(it)
    task, _ = ts.create_task(
        m.db, task_type="cdp_batch", params={"paper_ids": list(paper_ids)},
        items=items, requires_inspection=True,
        legacy_job={"kind": "batch_cdp", "status": "running", "detail": "",
                    "state": {"cdp": m._cdp_state_to_json(state)}})
    ts.start_task(m.db, task["id"], m._task_manager().boot_id)
    return int(task["id"]), m._cdp_load(int(task["id"]))


def _state(task_id: int) -> dict:
    import lithub.main as m
    return m._cdp_load(int(task_id))


def _wait_pending(task_id: int, timeout: float = 8.0):
    import time as _t
    deadline = _t.time() + timeout
    while _t.time() < deadline:
        st = _state(task_id)
        if st.get("pending"):
            return st["pending"]
        _t.sleep(0.05)
    raise AssertionError("gate never published its panel")


def _decide(task_id: int, action: str, remember: bool = False):
    import lithub.main as m
    return m.cdp_decide(int(task_id), m.DecideBody(action=action,
                                                  remember=remember))


def test_confirmed_publisher_covers_sibling_hosts():
    """sciencedirect.com confirmed -> pdf.sciencedirectassets.com (same
    strategy 'sciencedirect') must pass WITHOUT prompting again."""
    tid, _ = _fresh_batch(confirmed={"sciencedirect"})
    gate = _cdp_gate(tid)
    assert gate("pdf.sciencedirectassets.com") is True
    assert gate("www.sciencedirect.com") is True
    assert _state(tid)["pending_domain"] is None    # never prompted


def test_pending_key_is_the_publisher_name():
    """While a prompt is pending, the answer lands on the STRATEGY name (not
    the raw host) so later sibling hosts are covered."""
    tid, _ = _fresh_batch()
    gate = _cdp_gate(tid)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(tid)
    assert _state(tid)["pending_key"] == "mdpi"
    _decide(tid, "continue")                 # the human confirmed (same path as API)
    th.join(timeout=10)
    assert out.get("r") is True
    assert _state(tid)["confirmed_domains"] == {"mdpi"}


def test_skip_at_the_gate_answers_and_does_not_reject_the_publisher():
    """phase-9: skipping at the gate must return False (skip this paper) while
    leaving the publisher unconfirmed - the next paper asks again."""
    tid, _ = _fresh_batch()
    gate = _cdp_gate(tid)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(tid)
    _decide(tid, "skip_paper")
    th.join(timeout=10)
    assert out.get("r") is False
    st = _state(tid)
    assert "mdpi" not in st["confirmed_domains"], (
        "a per-paper skip must not confirm OR reject the supplier")
    assert st["skipped_paper"] == st["current"]


def test_skip_records_the_paper_not_the_publisher(isolated):
    """The bookkeeping a per-paper skip leaves behind: a job row with the
    reason and membership in the user's no-access group - nothing about the
    publisher."""
    import lithub.main as m
    pid, _ = isolated.upsert_paper("gate/skip", import_root="test")
    tid, _ = _fresh_batch([pid], current=pid, paper_row=pid)
    gate = m._cdp_gate(tid, downloader=None)
    out = {}
    th = threading.Thread(target=lambda: out.update(r=gate("www.mdpi.com")),
                          daemon=True)
    th.start()
    _wait_pending(tid)
    _decide(tid, "skip_paper")
    th.join(timeout=10)
    assert out.get("r") is False
    gid = isolated.group_id_by_name("不可获取-无权限/需付费")
    assert gid and pid in isolated.group_paper_ids(gid)
    jobs = [j for j in isolated.list_jobs(10)
            if j["paper_id"] == pid and j["status"] == "skipped_by_user"]
    assert jobs and "人工跳过" in jobs[0]["detail"]
    assert isolated.paper_skip(pid) is None    # no tick, no memory


def test_gate_marks_human_verify_before_publishing_pending_domain(monkeypatch):
    """Regression for the 2.0-b1 acceptance full-run failure: a poller may see
    pending_domain set only once items[pid] already reads 'human_verify'."""
    import lithub.main as m
    tid, _ = _fresh_batch([77], current=77, items_state={77: "opening"})
    seen = []

    def fake_open(task_id, paper_id, **kw):
        snap = _state(task_id)
        seen.append((snap.get("pending_domain"), snap["items"].get(paper_id),
                     kw.get("waiting"), kw.get("stage")))

    monkeypatch.setattr(m, "_open_panel", fake_open)
    monkeypatch.setattr(m, "_await_decision",
                        lambda *a, **k: ("continue", {"paper_id": 77,
                                                     "actions": ["continue"]}))
    gate = m._cdp_gate(tid)
    assert gate("example.invalid") is True
    assert seen and seen[0] == ("example.invalid", "human_verify", True,
                                "opening"), seen
