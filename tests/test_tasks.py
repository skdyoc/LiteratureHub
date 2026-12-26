"""Persistent task center (2.0-b2): schema, states, lease/heartbeat/recovery,
cancellation, retries, cleanup boundary, events retention, task APIs and
integration into convert/acquire/CDP/import/index/merge.  Temporary DBs only.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from lithub.services import tasks as ts


def _paper(m, name="task/p1", doi="10.9999/task-1", *, kind="article",
           title="Task center test paper", pdf=False):
    pid, _ = m.db.upsert_paper(name, import_root="test")
    m.db.set_field(pid, "kind", kind, "manual", 1.0)
    m.db.set_field(pid, "doi", doi, "manual", 1.0)
    m.db.set_field(pid, "title", title, "manual", 1.0)
    if pdf:
        m.db.set_status(pid, pdf_status="available")
    return pid


def _wait_api_task(client, task_id, timeout=20.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = client.get(f"/api/v1/tasks/{task_id}").json()
        if last.get("status") in ts.TERMINAL_STATUSES:
            return last
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} not terminal: {last}")


# ---------------------------------------------------------------- schema/api

def test_task_tables_and_status_checks_exist(client):
    import lithub.main as m
    names = {r[0] for r in m.db._conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"tasks", "task_items", "task_events", "task_artifacts",
            "tool_requests", "tool_invocations"} <= names
    # status CHECK rejects unknown states at the DB layer
    with pytest.raises(Exception):
        with m.db.tx() as c:
            c.execute(
                "INSERT INTO tasks(task_type, status, created_at, updated_at) "
                "VALUES('x','bogus','now','now')")
    # tool_invocations is append-only via triggers
    with pytest.raises(Exception):
        with m.db.tx() as c:
            c.execute(
                "INSERT INTO tool_invocations(invocation_id, request_id, "
                "tool_name, caller_id, credential_type, args_hash, outcome, "
                "boot_id, created_at) VALUES('ti_x',NULL,'t','c','external_client',"
                "'h','succeeded','b','now')")
            c.execute("UPDATE tool_invocations SET outcome='failed' WHERE invocation_id='ti_x'")


def test_convert_task_api_lifecycle_items_events_result_artifacts(client, monkeypatch):
    import lithub.main as m
    pid = _paper(m, "task/convert", "10.9999/task-conv")
    monkeypatch.setattr(m, "_convert_one",
                        lambda p: {"status": "converted", "md_path": "x.md",
                                   "images": 0, "job_id": 1})
    r = client.post("/api/v1/tasks", json={
        "task_type": "convert_md", "paper_ids": [pid]})
    assert r.status_code == 200, r.text
    task = r.json()
    tid = task["id"]
    final = _wait_api_task(client, tid)
    assert final["status"] == "succeeded"
    assert final["worker_id"]  # owning boot id recorded on the task
    items = client.get(f"/api/v1/tasks/{tid}/items").json()["items"]
    assert len(items) == 1 and items[0]["status"] == "succeeded"
    assert items[0]["outcome"] == "converted"
    events = client.get(f"/api/v1/tasks/{tid}/events").json()["events"]
    kinds = [e["event_type"] for e in events]
    assert "task_created" in kinds and "task_started" in kinds
    assert "item_succeeded" in kinds and "task_finished" in kinds
    res = client.get(f"/api/v1/tasks/{tid}/result").json()
    assert res["status"] == "succeeded"
    assert res["result"]["converted"] == 1
    arts = client.get(f"/api/v1/tasks/{tid}/artifacts").json()["artifacts"]
    man = [a for a in arts if a["kind"] == "manifest"]
    assert man and Path(man[0]["path"]).is_file()
    lst = client.get("/api/v1/tasks?task_type=convert_md").json()
    assert any(t["id"] == tid for t in lst["tasks"])


def test_task_api_rejects_unsupported_type_and_unknown_task(client):
    r = client.post("/api/v1/tasks", json={"task_type": "no_such_type"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "TASK_INVALID"
    r = client.get("/api/v1/tasks/999999")
    assert r.status_code == 404 and r.json()["error"]["code"] == "TASK_NOT_FOUND"


# ------------------------------------------------------- idempotency/conflict

def test_idempotency_key_same_params_reuses_different_params_conflicts(client, monkeypatch):
    import lithub.main as m
    p1 = _paper(m, "task/i1", "10.9999/i1")
    p2 = _paper(m, "task/i2", "10.9999/i2")
    monkeypatch.setattr(m, "_convert_one", lambda p: {"status": "converted"})
    r1 = client.post("/api/v1/tasks", json={
        "task_type": "convert_md", "paper_ids": [p1],
        "idempotency_key": "idem-conv-1"})
    assert r1.status_code == 200, r1.text
    t1 = r1.json()
    _wait_api_task(client, t1["id"])
    # repeat after completion: same task reused (never auto re-run)
    r2 = client.post("/api/v1/tasks", json={
        "task_type": "convert_md", "paper_ids": [p1],
        "idempotency_key": "idem-conv-1"})
    assert r2.status_code == 200, r2.text
    t2 = r2.json()
    assert t2["id"] == t1["id"] and t2["reused"] is True
    count = m.db._conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE task_type='convert_md' AND "
        "idempotency_key='idem-conv-1'").fetchone()[0]
    assert count == 1
    # different params with the same key -> 409 idempotency conflict
    r3 = client.post("/api/v1/tasks", json={
        "task_type": "convert_md", "paper_ids": [p2],
        "idempotency_key": "idem-conv-1"})
    assert r3.status_code == 409 and r3.json()["error"]["code"] == "TASK_IDEMPOTENCY_CONFLICT"
    # same key different task_type is independent
    t_other, _ = ts.create_task(m.db, task_type="other_type",
                                params={"x": 1}, items=[], idempotency_key="idem-x")
    t_conv, _ = ts.create_task(m.db, task_type="another_type",
                               params={"x": 1}, items=[], idempotency_key="idem-x")
    assert t_other["id"] != t_conv["id"]


def test_same_paper_same_type_active_conflict_409(client):
    import lithub.main as m
    pid = _paper(m, "task/conflict", "10.9999/conflict")
    active, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    ts.start_task(m.db, active["id"], m._task_manager().boot_id)
    try:
        r = client.post("/api/v1/acquire/batch", json={
            "paper_ids": [pid], "chain": "multisource"})
        assert r.status_code == 409, r.text
        err = r.json()["error"]
        assert err["code"] == "TASK_CONFLICT"
        assert err["details"]["conflicts"][0]["paper_id"] == pid
        # different task_type is allowed (no conflict)
        t2, _ = ts.create_task(
            m.db, task_type="other_kind", params={},
            items=[{"item_key": str(pid), "paper_id": pid}])
        assert t2["id"] != active["id"]
    finally:
        ts.finish_task(m.db, active["id"], "cancelled", cancelled=True)


# ------------------------------------------------------ cancel / checkpoint

def test_cancel_queued_is_immediate_and_terminal_cancel_conflicts(client):
    import lithub.main as m
    pid = _paper(m, "task/cancelq", "10.9999/cancelq")
    task, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}])
    r = client.post(f"/api/v1/tasks/{task['id']}/cancel")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["state"] == "cancelled" and body["immediate"] is True
    row = ts.get_task(m.db, task["id"])
    assert row["status"] == "cancelled" and row["cancel_requested"] is True
    item = ts.list_items(m.db, task["id"])[0]
    assert item["status"] == "cancelled" and item["active"] == 0
    events = [e["event_type"] for e in ts.list_events(m.db, task["id"])]
    assert "task_cancelled" in events
    # cancelling a finished task -> 409
    r2 = client.post(f"/api/v1/tasks/{task['id']}/cancel")
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "TASK_NOT_ACTIVE"


def test_running_cancel_sets_flag_checkpoint_stops_and_finish_guarded(client):
    import lithub.main as m
    pid = _paper(m, "task/cancelr", "10.9999/cancelr")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "worker-a")
    res = ts.request_cancel(m.db, tid)
    assert res["ok"] and res["state"] == "cancelling"
    cp = ts.checkpoint_status(m.db, tid, worker_id="worker-a")
    assert cp["stop"] is True and cp["reason"] == "cancel"
    # wrong worker cannot finish; terminal state is guarded
    assert ts.finish_task(m.db, tid, "succeeded", worker_id="worker-b")["ok"] is False
    fin = ts.finish_task(m.db, tid, "cancelled", cancelled=True,
                         worker_id="worker-a")
    assert fin["ok"] is True
    after = ts.finish_task(m.db, tid, "failed", worker_id="worker-a")
    assert after["ok"] is False and after["already_terminal"] is True
    assert ts.get_task(m.db, tid)["status"] == "cancelled"
    # terminal task mutations by a worker are rejected
    with pytest.raises(ts.TaskError) as ei:
        ts.update_item(m.db, tid, item_key=str(pid), status="failed")
    assert ei.value.code == "TASK_TERMINAL"


def test_force_cancel_after_grace_writes_manifest_and_guards_late_worker(client):
    import lithub.main as m
    pid = _paper(m, "task/force", "10.9999/force")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "worker-x")
    ts.request_cancel(m.db, tid)
    # make the cancel request look older than the grace period
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET cancel_requested_at=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))
    forced = ts.force_cancel_due(m.db, m.cfg.root, grace_s=1.0)
    assert [f["task_id"] for f in forced] == [tid]
    row = ts.get_task(m.db, tid)
    assert row["status"] == "cancelled"
    assert row["result"]["forced_cancel"] is True
    arts = ts.list_artifacts(m.db, tid)
    man = [a for a in arts if a["scope"] == "manifest"]
    assert man and Path(man[0]["path"]).is_file()
    manifest = json.loads(Path(man[0]["path"]).read_text(encoding="utf-8"))
    assert manifest["task_id"] == tid and manifest["status"] == "cancelled"
    # a late worker cannot overwrite the terminal state
    assert ts.finish_task(m.db, tid, "succeeded", worker_id="worker-x")["ok"] is False
    assert ts.get_task(m.db, tid)["status"] == "cancelled"
    # second sweep is a no-op
    assert ts.force_cancel_due(m.db, m.cfg.root, grace_s=1.0) == []


# --------------------------------------------------------- lease / recovery

def test_heartbeat_renews_lease_and_lost_worker_is_detected(client):
    import lithub.main as m
    pid = _paper(m, "task/hb", "10.9999/hb")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "worker-hb", lease_s=5)
    old_until = ts.get_task(m.db, tid)["lease_until"]
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=?, heartbeat_at=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00", tid))
    renewed = ts.heartbeat_worker(m.db, "worker-hb", lease_s=60)
    assert renewed == [tid]
    row = ts.get_task(m.db, tid)
    assert row["lease_until"] > old_until or row["lease_until"] > "2000-01-01T00:00:00+00:00"
    # lease owner mismatch makes checkpoints stop (lost lease)
    cp = ts.checkpoint_status(m.db, tid, worker_id="someone-else")
    assert cp["stop"] is True and cp["reason"] == "lost"


def test_recovery_only_preempts_expired_dead_workers_and_is_idempotent(client):
    import lithub.main as m
    from lithub.services.tasks import task_manifest_path
    pid = _paper(m, "task/rec", "10.9999/rec")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "dead-boot")
    ts.update_item(m.db, tid, item_key=str(pid), status="running",
                   outcome="fetching")
    # active lease: not a candidate
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new-boot")
    assert res == []
    assert ts.get_task(m.db, tid)["status"] == "running"
    # expired lease + live local runtime -> never preempted
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new-boot",
                                 active_task_ids=[tid])
    assert res == [] and ts.get_task(m.db, tid)["status"] == "running"
    res = ts.recover_stale_tasks(
        m.db, m.cfg.root, current_boot_id="new-boot",
        is_worker_alive=lambda task: task["id"] == tid)
    assert res == [] and ts.get_task(m.db, tid)["status"] == "running"
    # dead worker + expired lease -> interrupted via conditional update
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new-boot")
    assert len(res) == 1 and res[0]["task_id"] == tid
    assert res[0]["status"] == "interrupted"
    row = ts.get_task(m.db, tid)
    assert row["status"] == "interrupted" and row["lease_until"] is None
    item = ts.list_items(m.db, tid)[0]
    assert item["status"] == "interrupted" and item["active"] == 0
    assert task_manifest_path(m.cfg.root, tid).is_file()
    # second recovery does nothing (no duplicate transitions/events)
    ev_before = len(ts.list_events(m.db, tid))
    assert ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new-boot") == []
    assert len(ts.list_events(m.db, tid)) == ev_before


def test_manager_recover_does_not_preempt_worker_holding_current_lease(client):
    import lithub.main as m
    pid = _paper(m, "task/live", "10.9999/live")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, m._task_manager().boot_id)
    # even with an expired timestamp, the live process holds the OS lock for
    # this boot id, so manager.recover must not preempt it
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))
    assert m._task_manager().recover() == []
    assert ts.get_task(m.db, tid)["status"] == "running"
    ts.finish_task(m.db, tid, "cancelled", cancelled=True)


def test_awaiting_user_expiry_and_queued_items_preserved_for_retry(client):
    import lithub.main as m
    p1 = _paper(m, "task/aw1", "10.9999/aw1")
    p2 = _paper(m, "task/aw2", "10.9999/aw2")
    task, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [p1, p2]},
        items=[{"item_key": str(p1), "paper_id": p1},
               {"item_key": str(p2), "paper_id": p2}])
    tid = task["id"]
    ts.start_task(m.db, tid, "dead-boot")
    ts.set_task_awaiting(m.db, tid, waiting=True,
                         awaiting_until="2000-01-01T00:00:00+00:00")
    ts.update_item(m.db, tid, item_key=str(p1), status="awaiting_user",
                   outcome="human_verify")
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new")
    assert res and res[0]["status"] == "expired"
    items = {i["item_key"]: i for i in ts.list_items(m.db, tid)}
    assert items[str(p1)]["status"] == "expired"
    assert items[str(p2)]["status"] == "queued"      # untouched for explicit retry
    assert ts.get_task(m.db, tid)["status"] == "expired"


def test_cdp_recovery_marks_interrupted_inspection_required_and_keeps_scene(client):
    import lithub.main as m
    from lithub.services.tasks import task_manifest_path
    pid = _paper(m, "task/cdp", "10.9999/cdp-rec")
    st = m._new_cdp_state([pid])
    st["current"] = pid
    st["items"][pid] = "human_verify"
    st["pending"] = {"kind": "domain_gate", "paper_id": pid,
                     "actions": ["continue", "skip_paper", "cancel"]}
    task, _ = ts.create_task(
        m.db, task_type="cdp_batch", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}],
        requires_inspection=True,
        legacy_job={"kind": "batch_cdp", "status": "running", "detail": "",
                    "state": {"cdp": m._cdp_state_to_json(st)}})
    tid = task["id"]
    ts.start_task(m.db, tid, "dead-cdp")
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new")
    assert res and res[0]["status"] == "interrupted"
    row = ts.get_task(m.db, tid)
    assert row["status"] == "interrupted" and row["inspection_required"] is True
    state = m._cdp_load(row)
    assert state["pending"]["paper_id"] == pid
    assert state["items"][pid] == "human_verify"
    assert task_manifest_path(m.cfg.root, tid).is_file()
    # progress endpoint returns the persisted interrupted scene (after restart)
    pr = client.get(f"/api/cdp/batch/{tid}/progress")
    assert pr.status_code == 200, pr.text
    body = pr.json()
    assert body["state"] == "interrupted"
    assert body["interrupted"] is True and body["inspection_required"] is True
    assert body["pending"]["paper_id"] == pid
    # retry without acknowledgement is refused; explicit ack creates new task
    r = client.post(f"/api/v1/tasks/{tid}/retry", json={})
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "TASK_INSPECTION_REQUIRED"
    monkeypatch_cdp = pytest.MonkeyPatch()
    monkeypatch_cdp.setattr(m, "_cdp_batch_run", lambda *a, **k: None)
    try:
        r2 = client.post(f"/api/v1/tasks/{tid}/retry",
                         json={"inspection_acknowledged": True})
        assert r2.status_code == 200, r2.text
        new_task = r2.json()
        assert new_task["id"] != tid
        assert new_task["retry_of_task_id"] == tid
        assert new_task["requires_inspection"] is True
        # new task is its own fresh task, old interrupted scene is preserved
        assert ts.get_task(m.db, tid)["status"] == "interrupted"
        client.post(f"/api/v1/tasks/{new_task['id']}/cancel")
    finally:
        monkeypatch_cdp.undo()


def test_generic_retry_reuses_stable_item_idempotency_key_and_skips_success(client, monkeypatch):
    import lithub.main as m
    p_ok = _paper(m, "task/rt1", "10.9999/rt1")
    p_bad = _paper(m, "task/rt2", "10.9999/rt2")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource",
                                           "paper_ids": [p_ok, p_bad]},
        items=[{"item_key": str(p_ok), "paper_id": p_ok,
                "idempotency_key": "stable-key-ok"},
               {"item_key": str(p_bad), "paper_id": p_bad,
                "idempotency_key": "stable-key-retry"}])
    tid = task["id"]
    ts.start_task(m.db, tid, "dead-worker")
    items = {i["item_key"]: i for i in ts.list_items(m.db, tid)}
    ts.update_item(m.db, tid, item_key=str(p_ok), status="succeeded",
                   outcome="downloaded", result={"asset_id": "a_old"},
                   finished=True)
    ts.update_item(m.db, tid, item_key=str(p_bad), status="failed",
                   outcome="error", reason="network", finished=True)
    ts.finish_task(m.db, tid, "partial", result={"partial": True},
                   worker_id="dead-worker")
    calls = []
    from lithub.acquire import runner as acquire_runner
    monkeypatch.setattr(acquire_runner, "launch_task",
                        lambda *a, **k: calls.append((a, k)))
    r = client.post(f"/api/v1/tasks/{tid}/retry", json={})
    assert r.status_code == 200, r.text
    new_task = r.json()
    assert new_task["retry_of_task_id"] == tid
    new_items = ts.list_items(m.db, new_task["id"])
    assert len(new_items) == 1
    assert new_items[0]["paper_id"] == p_bad
    assert new_items[0]["idempotency_key"] == "stable-key-retry"
    assert new_items[0]["retry_count"] == 1
    assert calls and new_items[0]["item_key"] == str(p_bad)
    # cleaning active retry task
    client.post(f"/api/v1/tasks/{new_task['id']}/cancel")


# ------------------------------------------------------------------- cleanup

def test_cleanup_only_deletes_task_temp_inside_own_root(client, tmp_path):
    import lithub.main as m
    pid = _paper(m, "task/clean", "10.9999/clean")
    task, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "w")
    ts.finish_task(m.db, tid, "failed", worker_id="w")
    temp_root = ts.task_temp_root(m.cfg.root, tid)
    temp_root.mkdir(parents=True, exist_ok=True)
    inside = temp_root / "scratch.bin"
    inside.write_bytes(b"12345")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"keep")
    final_like = temp_root / "final.bin"
    final_like.write_bytes(b"asset")
    ts.add_artifact(m.db, tid, kind="tmp", scope="task_temp",
                    label="scratch", path=inside)
    ts.add_artifact(m.db, tid, kind="tmp", scope="task_temp",
                    label="escape", path=outside)
    ts.add_artifact(m.db, tid, kind="pdf", scope="final_asset",
                    label="final", path=final_like)
    man = ts.write_manifest(m.db, tid, m.cfg.root)
    ts.add_artifact(m.db, tid, kind="manifest", scope="manifest",
                    label="manifest.json", path=man["path"],
                    sha256=man["sha256"], size=man["size"])
    r = client.post(f"/api/v1/tasks/{tid}/cleanup")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["cleaned"] == [str(inside)]
    assert len(body["rejected"]) == 1 and str(outside) in body["rejected"][0]["path"]
    assert not inside.exists()
    assert outside.read_bytes() == b"keep"
    assert final_like.read_bytes() == b"asset"
    assert Path(man["path"]).is_file()
    # idempotent second call
    r2 = client.post(f"/api/v1/tasks/{tid}/cleanup")
    assert r2.status_code == 200 and r2.json()["cleaned"] == []
    # inactive requirement + inspection guard
    active, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}])
    ra = client.post(f"/api/v1/tasks/{active['id']}/cleanup")
    assert ra.status_code == 409 and ra.json()["error"]["code"] == "TASK_ACTIVE"
    insp, _ = ts.create_task(m.db, task_type="cdp_batch", params={},
                             items=[], requires_inspection=True)
    ts.start_task(m.db, insp["id"], "w")
    ts.finish_task(m.db, insp["id"], "interrupted", worker_id="w",
                   inspection_required=True)
    ri = client.post(f"/api/v1/tasks/{insp['id']}/cleanup")
    assert ri.status_code == 409 and ri.json()["error"]["code"] == "TASK_INSPECTION_REQUIRED"
    rf = client.post(f"/api/v1/tasks/{insp['id']}/cleanup", json={"force": True})
    assert rf.status_code == 200


# ----------------------------------------------------------- events retention

def test_events_compaction_and_redaction(client):
    import lithub.main as m
    task, _ = ts.create_task(m.db, task_type="other", params={}, items=[])
    tid = task["id"]
    token = "lh_" + "Z" * 40
    for i in range(ts.EVENT_LIMIT + 30):
        msg = f"event {i}"
        if i == 5:
            msg += f" token={token} Bearer {token}"
        ts.append_event(m.db, tid, "probe", msg)
    events = ts.list_events(m.db, tid, limit=1000)
    assert len(events) <= ts.EVENT_LIMIT
    assert events[0]["event_type"] == "task_created"
    assert any(e["message"].startswith("event 0") for e in events[:25])
    assert not any(e["message"] == "event 30" for e in events)
    assert any(e["event_type"] == "events_compacted" for e in events)
    assert not any(token in json.dumps(e, ensure_ascii=False) for e in events)
    # activity tasks' events are not globally wiped; cleanup does not drop them
    assert ts.list_events(m.db, tid, limit=10)


# ------------------------------------------------------- integration: merge

def test_merge_and_undo_are_recorded_as_tasks_and_audit_survives(client):
    import lithub.main as m
    a = _paper(m, "task/merge-a", "10.9999/m1", title="Merge A")
    b = _paper(m, "task/merge-b", "10.9999/m1", title="Merge B")
    r = client.post(f"/api/merge/{a}/{b}")
    assert r.status_code == 200, r.text
    result = r.json()
    merges = [t for t in client.get("/api/v1/tasks?task_type=merge").json()["tasks"]]
    assert merges and merges[0]["status"] == "succeeded"
    mtid = merges[0]["id"]
    items = ts.list_items(m.db, mtid)
    assert any(i["paper_id"] is None for i in items)  # dropped paper FK SET NULL
    events_before = [e["event_type"] for e in ts.list_events(m.db, mtid)]
    assert "task_created" in events_before and "item_succeeded" in events_before
    ru = client.post(f"/api/merge/undo/{result['merge_log_id']}")
    assert ru.status_code == 200, ru.text
    assert m.db.paper_row(b) is not None
    undos = [t for t in client.get("/api/v1/tasks?task_type=merge_undo").json()["tasks"]]
    assert undos and undos[0]["status"] == "succeeded"
    # merge task events survive the merge/undo
    assert [e["event_type"] for e in ts.list_events(m.db, mtid)] == events_before


# ------------------------------------------- integration: import / index

def test_import_and_index_rebuild_are_recorded_as_tasks(client, papers_root):
    import lithub.main as m
    r = client.post("/api/import", json={"root": str(papers_root),
                                         "enrich": False})
    assert r.status_code == 200, r.text
    tasks = [t for t in client.get("/api/v1/tasks?task_type=import_folder").json()["tasks"]]
    assert tasks and tasks[0]["status"] == "succeeded"
    tid = tasks[0]["id"]
    items = client.get(f"/api/v1/tasks/{tid}/items").json()["items"]
    assert len(items) >= 3 and all(i["paper_id"] for i in items)
    arts = client.get(f"/api/v1/tasks/{tid}/artifacts").json()["artifacts"]
    rep = [a for a in arts if a["kind"] == "report"]
    assert rep and Path(rep[0]["path"]).is_file()
    pid = items[0]["paper_id"]
    ri = client.post("/api/v1/tasks", json={
        "task_type": "index_rebuild", "params": {"paper_ids": [pid]}})
    assert ri.status_code == 200, ri.text
    idx = ri.json()
    assert idx["task_type"] == "index_rebuild"
    assert idx["status"] in ("succeeded", "partial")
    assert idx["items"] and idx["items"][0]["paper_id"] == pid
    # invalid paper id is rejected honestly
    bad = client.post("/api/v1/tasks", json={
        "task_type": "index_rebuild", "params": {"paper_ids": [999999]}})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "TASK_INVALID"


def test_import_elsevier_and_pdf_create_tasks(client):
    pdf = b"%PDF-1.4 task-import " + b"x" * 100
    r = client.post("/api/import/pdf?enrich=false",
                    files={"files": ("task-import.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    tasks = [t for t in client.get("/api/v1/tasks?task_type=import_pdf").json()["tasks"]]
    assert tasks and tasks[0]["status"] == "succeeded"
    r2 = client.post("/api/import/elsevier", json={
        "entries": [{"doi": "10.9999/els-task", "title": "Elsevier task paper",
                     "journal": "J", "year": 2023}],
        "fetch_abstract": False})
    assert r2.status_code == 200, r2.text
    tasks2 = [t for t in client.get("/api/v1/tasks?task_type=import_elsevier").json()["tasks"]]
    assert tasks2 and tasks2[0]["status"] == "succeeded"


# --------------------------------------------------- 2.0-b2 acceptance round 1

def test_resolve_task_prefers_legacy_batch_id_over_colliding_task_id(client):
    import lithub.main as m

    pid = _paper(m, "task/collide", "10.9999/collide")
    t1, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}],
        legacy_job={"kind": "batch_convert", "status": "running",
                    "detail": "total=1 done=0",
                    "state": m._make_convert_state([pid])})
    t2, _ = ts.create_task(
        m.db, task_type="merge", params={"keep_id": pid, "drop_id": pid + 9999},
        items=[])
    cdp_state = m._new_cdp_state([pid])
    t3, _ = ts.create_task(
        m.db, task_type="cdp_batch", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}],
        requires_inspection=True,
        legacy_job={"kind": "batch_cdp", "status": "running",
                    "detail": "total=1 done=0",
                    "state": {"cdp": m._cdp_state_to_json(cdp_state)}})
    assert (t1["id"], t1["legacy_job_id"]) == (1, 1)
    assert (t2["id"], t2["legacy_job_id"]) == (2, None)
    assert (t3["id"], t3["legacy_job_id"]) == (3, 2)

    # batch_id 2 belongs to t3 (legacy_job_id=2), not to task id 2 (merge)
    resolved = ts.resolve_task(m.db, 2)
    assert resolved and resolved["id"] == 3
    assert resolved["task_type"] == "cdp_batch"
    assert ts.resolve_task(m.db, 1)["id"] == 1
    assert ts.resolve_task(m.db, 3)["id"] == 3       # no legacy 3 -> task id
    assert ts.resolve_task(m.db, 2, task_type="merge") is None
    assert m._cdp_task(2)["id"] == 3
    # the task API stays keyed by tasks.id
    assert client.get("/api/v1/tasks/2").json()["task_type"] == "merge"
    assert client.get("/api/v1/tasks/3").json()["task_type"] == "cdp_batch"
    # legacy progress + CDP panel endpoints resolve batch id 2 to task 3
    bp = client.get("/api/batch-progress/2")
    assert bp.status_code == 200, bp.text
    assert bp.json()["task_id"] == 3 and bp.json()["batch_id"] == 2
    bp1 = client.get("/api/batch-progress/1")
    assert bp1.status_code == 200 and bp1.json()["task_id"] == 1
    cp = client.get("/api/cdp/batch/2/progress")
    assert cp.status_code == 200, cp.text
    assert cp.json()["task_id"] == 3 and cp.json()["batch_id"] == 2
    cf = client.post("/api/cdp/batch/2/confirm-domain",
                     json={"domain": "example.org", "ok": True})
    assert cf.status_code == 200, cf.text
    # action=continue with no pending card -> 409 (not 404), proving resolution
    dec = client.post("/api/cdp/batch/2/decide", json={"action": "continue"})
    assert dec.status_code == 409, dec.text
    can = client.post("/api/cdp/batch/2/cancel")
    assert can.status_code == 200, can.text
    assert ts.get_task(m.db, 3)["status"] == "cancelled"

    # acquire runner progress also uses the legacy-first batch id namespace:
    # legacy job 3 collides with task id 3 (the cancelled cdp task above)
    t4, _ = ts.create_task(
        m.db, task_type="acquire",
        params={"chain": "multisource", "paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}],
        legacy_job={"kind": "batch_acquire", "status": "running",
                    "detail": "chain=multisource total=1 done=0",
                    "state": {"total": 1, "done": 0, "current": None,
                              "items": {str(pid): "queued"},
                              "chain": "multisource", "sources": {},
                              "rejected": [], "state": "running",
                              "cancelled": False}})
    assert (t4["id"], t4["legacy_job_id"]) == (4, 3)
    assert ts.resolve_task(m.db, 3)["id"] == 4
    bp3 = client.get("/api/batch-progress/3")
    assert bp3.status_code == 200, bp3.text
    assert bp3.json()["task_id"] == 4
    assert bp3.json()["chain"] == "multisource"


def test_heartbeat_does_not_mark_spawned_queued_task_lost(client):
    import lithub.main as m
    from lithub.task_manager import TaskManager

    pid = _paper(m, "task/hb-race", "10.9999/hb-race")
    task, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    mgr = TaskManager(cfg=m.cfg, db=m.db, root=m.cfg.root, boot_id="hb-boot")
    gate = threading.Event()
    outcome: dict = {}

    def worker():
        gate.wait(5.0)
        outcome["start"] = ts.start_task(m.db, tid, mgr.boot_id)
        outcome["status"] = ts.get_task(m.db, tid)["status"]

    try:
        mgr.spawn(tid, worker, name="hb-race-worker")
        assert tid in mgr.local_active_task_ids()
        # worker is spawned but blocked before start_task; task is queued
        tick = mgr.heartbeat_once()
        assert tick["lost"] == [] and tid not in mgr._lost
        assert mgr.should_stop(tid) is False
        assert mgr.checkpoint(tid)["stop"] is False
        assert ts.get_task(m.db, tid)["status"] == "queued"
        gate.set()
        assert mgr.wait_task(tid, 5.0)
        assert outcome["start"]["started"] is True
        assert outcome["status"] == "running"
        assert mgr.should_stop(tid) is False
        tick2 = mgr.heartbeat_once()
        assert tid in tick2["renewed"] and tid not in tick2["lost"]
        assert mgr.should_stop(tid) is False
    finally:
        gate.set()
        try:
            mgr.wait_task(tid, 5.0)
        except Exception:
            pass
        row = ts.get_task(m.db, tid)
        if row["status"] in ts.ACTIVE_STATUSES:
            ts.finish_task(m.db, tid, "cancelled", cancelled=True,
                           worker_id=mgr.boot_id)


def test_terminal_guards_block_late_state_and_item_mutations(client):
    import lithub.main as m

    pid = _paper(m, "task/guard", "10.9999/guard")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "w1")
    ts.finish_task(m.db, tid, "failed", worker_id="w1", result={"keep": 1})
    state_before = ts.get_state(m.db, tid)
    items_before = [i["id"] for i in ts.list_items(m.db, tid)]
    with pytest.raises(ts.TaskConflict) as ei:
        ts.update_state(m.db, tid, {"late": True}, merge=True)
    assert ei.value.code == "TASK_TERMINAL"
    with pytest.raises(ts.TaskConflict) as ei2:
        ts.add_item(m.db, tid, item_key="late-item", item_type="paper",
                    paper_id=pid)
    assert ei2.value.code == "TASK_TERMINAL"
    assert ts.get_state(m.db, tid) == state_before
    assert [i["id"] for i in ts.list_items(m.db, tid)] == items_before

    # same guard after force-cancel of a stuck running task
    pid2 = _paper(m, "task/guard2", "10.9999/guard2")
    task2, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid2]},
        items=[{"item_key": str(pid2), "paper_id": pid2}])
    tid2 = task2["id"]
    ts.start_task(m.db, tid2, "w2")
    ts.request_cancel(m.db, tid2)
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET cancel_requested_at=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid2))
    forced = ts.force_cancel_due(m.db, m.cfg.root, grace_s=1.0)
    assert [f["task_id"] for f in forced] == [tid2]
    state2 = ts.get_state(m.db, tid2)
    with pytest.raises(ts.TaskConflict) as ei3:
        ts.update_state(m.db, tid2, {"late": True})
    assert ei3.value.code == "TASK_TERMINAL"
    with pytest.raises(ts.TaskConflict) as ei4:
        ts.add_item(m.db, tid2, item_key="late-item", item_type="paper",
                    paper_id=pid2)
    assert ei4.value.code == "TASK_TERMINAL"
    assert ts.get_state(m.db, tid2) == state2
    assert len(ts.list_items(m.db, tid2)) == 1


def test_recovery_skips_when_liveness_probe_raises(client, monkeypatch):
    import lithub.main as m
    from lithub.task_manager import TaskManager

    pid = _paper(m, "task/probe", "10.9999/probe")
    task, _ = ts.create_task(
        m.db, task_type="acquire", params={"chain": "multisource"},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    ts.start_task(m.db, tid, "possibly-live")
    ts.update_item(m.db, tid, item_key=str(pid), status="running",
                   outcome="fetching")
    with m.db.tx() as c:
        c.execute("UPDATE tasks SET lease_until=? WHERE id=?",
                  ("2000-01-01T00:00:00+00:00", tid))

    def boom(_task):
        raise RuntimeError("liveness probe unavailable")

    assert ts.recover_stale_tasks(
        m.db, m.cfg.root, current_boot_id="new", is_worker_alive=boom) == []
    row = ts.get_task(m.db, tid)
    assert row["status"] == "running" and row["worker_id"] == "possibly-live"
    item = ts.list_items(m.db, tid)[0]
    assert item["status"] == "running" and item["active"] == 1

    # manager's probe failure is equally conservative
    import lithub.core.lock as lock_mod

    def probe_boom(_root):
        raise OSError("cannot probe lock")

    with monkeypatch.context() as mp:
        mp.setattr(lock_mod, "probe_lock", probe_boom)
        mgr = TaskManager(cfg=m.cfg, db=m.db, root=m.cfg.root, boot_id="new")
        assert mgr.recover() == []
        assert ts.get_task(m.db, tid)["status"] == "running"

    # once the probe works again and confirms the worker is gone, recovery proceeds
    res = ts.recover_stale_tasks(m.db, m.cfg.root, current_boot_id="new")
    assert len(res) == 1 and res[0]["task_id"] == tid
    assert res[0]["status"] == "interrupted"


def test_import_elsevier_idempotent_replay_returns_first_call_shape(client):
    entries = [
        {"doi": "10.9999/els-replay", "title": "Elsevier replay paper",
         "journal": "J", "year": 2024},
        {"title": ""},
    ]
    body = {"entries": entries, "fetch_abstract": False,
            "idempotency_key": "els-replay-1"}
    r1 = client.post("/api/import/elsevier", json=body)
    assert r1.status_code == 200, r1.text
    first = r1.json()
    r2 = client.post("/api/import/elsevier", json=body)
    assert r2.status_code == 200, r2.text
    second = r2.json()
    assert second == first
    assert isinstance(first["imported"], list) and len(first["imported"]) == 1
    assert isinstance(first["skipped"], list)
    assert isinstance(first["errors"], list) and len(first["errors"]) == 1
    # the stored task result also keeps the compact audit counts
    tasks = client.get(
        "/api/v1/tasks?task_type=import_elsevier").json()["tasks"]
    assert tasks and tasks[0]["result"]["imported"] == 1
    assert tasks[0]["result"]["errors"] == 1
