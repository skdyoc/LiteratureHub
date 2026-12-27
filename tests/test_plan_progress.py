from types import SimpleNamespace

from lithub.services import acquisition, tasks


def test_cancelled_plan_does_not_leave_unattempted_items_running(db):
    ids = [db.upsert_paper(f"cancel/{i}", import_root="test")[0] for i in range(2)]
    tid = tasks.create_task(db, task_type="acquire_plan", params={"paper_ids": ids},
        items=[dict(item_key=str(pid), item_type="paper", paper_id=pid) for pid in ids],
        created_by="unit")[0]["id"]
    manager = SimpleNamespace(boot_id="unit-worker", should_stop=lambda _: True)
    acquisition._run(db, manager, tid, ["multisource"], ids, None)
    assert tasks.get_task(db, tid)["status"] == "cancelled"
    assert all(i["status"] == "cancelled" and not i["attempts"] and not i["started_at"]
               for i in tasks.list_items(db, tid))


def test_parent_livesync_one_running_one_rejected_and_one_queued(db, monkeypatch):
    ids = [db.upsert_paper(f"test/{i}", import_root="test")[0] for i in range(3)]
    boot = "unit-worker"
    def make(kind, group):
        return tasks.create_task(db, task_type=kind, params={"paper_ids": group},
            items=[dict(item_key=str(pid), item_type="paper", paper_id=pid) for pid in group],
            created_by="unit")[0]["id"]

    parent = make("acquire_plan", ids)
    child = make("acquire", ids[:2])
    tasks.start_task(db, child, boot)
    tasks.update_item(db, child, item_key=str(ids[0]), status="running",
                      outcome="fetching: mirror · proxy", started=True)
    observed = []

    def checkpoint(_):
        rows = tasks.list_items(db, parent)
        observed.append([i["status"] for i in rows])
        if len(observed) == 1:
            assert rows[0]["outcome"] == "fetching: mirror · proxy"
            assert not rows[1]["started_at"]
            tasks.update_item(db, child, item_key=str(ids[0]), status="failed", finished=True,
                              outcome="verification_required", reason="challenge")
            tasks.update_item(db, child, item_key=str(ids[1]), status="running", started=True)
        else:
            assert rows[0]["reason"] == "challenge" and rows[0]["attempts"] == 1
            tasks.update_item(db, child, item_key=str(ids[1]), status="failed", finished=True)
            tasks.finish_task(db, child, "failed", worker_id=boot)
    monkeypatch.setattr(acquisition, "time", SimpleNamespace(sleep=checkpoint))
    manager = SimpleNamespace(boot_id=boot, should_stop=lambda _: False)
    launch = lambda *_: {"task_id": child, "rejected": [{"paper_id": ids[2], "reason": "no doi"}]}
    acquisition._run(db, manager, parent, ["multisource"], ids, launch)
    assert observed == [["running", "queued", "failed"], ["failed", "running", "failed"]]
    assert [i["attempts"] for i in tasks.list_items(db, parent)] == [1, 1, 0]
    assert all(i["finished_at"] for i in tasks.list_items(db, parent))
    assert len([e for e in tasks.list_events(db, parent) if e["event_type"] == "source_attempt"]) == 2

def test_small_windows_reach_browser_before_the_next_group(db):
    ids = [db.upsert_paper(f"fallback/{i}", import_root="test")[0] for i in range(5)]
    manager = SimpleNamespace(boot_id="unit-worker", should_stop=lambda _: False)
    def run(size):
        parent = tasks.create_task(db, task_type="acquire_plan", params={"paper_ids": ids},
            items=[dict(item_key=str(pid), item_type="paper", paper_id=pid) for pid in ids],
            created_by="unit")[0]["id"]
        calls = []
        def launch(name, group, key):
            calls.append((name, group, key))
            return {"rejected": [{"paper_id": pid, "reason": "no doi"} for pid in group]}
        acquisition._run(db, manager, parent, ["multisource", "cdp"], ids, launch, size)
        assert len(set(c[2] for c in calls)) == len(calls)
        assert all(i["attempts"] == 0 and len(i["result"]["history"]) == 2 and i["status"] == "failed"
                   for i in tasks.list_items(db, parent))
        return [(name, group) for name, group, key in calls]
    assert run(0) == [("multisource", ids), ("cdp", ids)]
    assert run(2) == [(name, ids[i:i + 2]) for i in range(0, 5, 2)
                      for name in ("multisource", "cdp")]


def test_plan_preserves_50_paper_limit_and_118_outcomes(db):
    ids = [db.upsert_paper(f"split/{n}")[0] for n in range(118)]
    parent = tasks.create_task(db, task_type="acquire_plan", params={"paper_ids": ids},
        items=[dict(item_key=str(pid), item_type="paper", paper_id=pid) for pid in ids],
        created_by="unit")[0]["id"]
    manager = SimpleNamespace(boot_id="test", should_stop=lambda _: False)
    batches = []
    def launch(name, group, key):
        batches.append(group)
        return {"rejected": [{"paper_id": pid, "reason": "no doi"} for pid in group]}
    acquisition._run(db, manager, parent, ["multisource"], ids, launch, 3)
    assert [len(batch) for batch in batches] == [50, 50, 18]
    assert tasks.get_task(db, parent)["result"]["counts"] == {"blocked": 118}


def test_acquire_batch_routes_118_to_plan(client, monkeypatch):
    import lithub.main as main
    seen = []
    def plan(names, ids, convert, key, by):
        seen.append((names, ids))
        return {"task_id": 71}
    monkeypatch.setattr(main, "_acquisition_plan", plan)
    ids = list(range(1, 119))
    r = client.post("/api/v1/acquire/batch", json={"chain": "multisource", "paper_ids": ids})
    assert r.status_code == 200 and seen == [(["multisource"], ids)]
    assert client.post("/api/v1/acquire/batch", json={"paper_ids": ids}).status_code == 422
