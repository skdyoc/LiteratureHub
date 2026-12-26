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
    assert [i["attempts"] for i in tasks.list_items(db, parent)] == [1, 1, 1]
    assert all(i["finished_at"] for i in tasks.list_items(db, parent))
    assert len([e for e in tasks.list_events(db, parent) if e["event_type"] == "source_attempt"]) == 3
