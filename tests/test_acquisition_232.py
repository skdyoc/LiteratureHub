"""Offline acceptance of the durable acquisition plan and PDF eligibility."""
from types import SimpleNamespace
import time

from lithub.services import tasks, acquisition
from lithub.acquire import runner
from conftest import attach_readable_pdf


def test_preflight_rechecks_bytes_and_rejected_items_never_count_as_downloads(client, tmp_path):
    from lithub import main as m
    from lithub.asset_store import AssetStore
    ids = [m.db.upsert_paper("quality/%s" % i)[0] for i in range(4)]
    available, truncated, absent, no_doi = ids
    for pid in ids[:3]:
        m.db.set_field(pid, "doi", f"10.9999/quality-{pid}", "manual", 1.0)
    attach_readable_pdf(m, available)
    source = tmp_path / "truncated.pdf"
    source.write_bytes(b"%PDF-1.4" + b"z" * 3800)
    AssetStore(m.cfg, m.db).observe_file(paper_id=truncated, kind="pdf", path=source,
                                      rel_path=source.name, idempotency_key="truncated")
    m.db.set_status(absent, pdf_status="available")
    result = client.post("/api/v1/acquire/preflight/check", json={"paper_ids": ids})
    assert result.status_code == 200, result.text
    assert result.json()["eligible"] == [truncated, absent, no_doi]
    assert runner._eligibility(m.db, ids, "", m.cfg)[0] == [truncated, absent]
    assert source.stat().st_size == 3808
    plan = m._acquisition_plan(["multisource"], [available, no_doi], False, None, "test")
    for _ in range(100):
        task = tasks.get_task(m.db, plan["task_id"])
        if task["status"] in tasks.TERMINAL_STATUSES:
            break
        time.sleep(.02)
    assert task["result"]["children"] == []
    assert task["result"]["counts"] == {"existing": 1, "blocked": 1}
    assert task["result"]["downloaded"] == 0
    assert all(not i["started_at"] and not i["attempts"] for i in tasks.list_items(m.db, task["id"]))


def test_failed_paper_reaches_browser_while_another_http_request_is_still_waiting(db, monkeypatch):
    ids = [db.upsert_paper(f"lanes/{n}")[0] for n in range(3)]
    def make(kind, group):
        return tasks.create_task(db, task_type=kind, params={"paper_ids": group},
            items=[dict(item_key=str(pid), item_type="paper", paper_id=pid) for pid in group],
            created_by="unit")[0]["id"]
    parent = make("acquire_plan", ids)
    http = make("acquire", ids)
    tasks.start_task(db, http, "test")
    tasks.update_item(db, http, item_key=str(ids[0]), status="failed", started=True,
                      outcome="site_unreachable", finished=True)
    tasks.update_item(db, http, item_key=str(ids[1]), status="running", started=True)
    tasks.update_item(db, http, item_key=str(ids[2]), status="failed", started=True,
                      outcome="skipped_by_user", finished=True)
    calls = []
    def launch(name, group, key):
        calls.append((name, list(group)))
        if name == "multisource":
            return {"task_id": http}
        assert group == [ids[0]]
        assert tasks.get_task(db, http)["status"] == "running"
        tasks.update_item(db, http, item_key=str(ids[1]), status="succeeded", finished=True,
                          outcome="downloaded", result={"asset_id": "newly-landed"})
        tasks.finish_task(db, http, worker_id="test")
        return {"rejected": [{"paper_id": ids[0], "reason": "CDP only restriction"}]}
    ticks = []
    def pause(_):
        ticks.append(1)
        assert len(ticks) < 6
    monkeypatch.setattr(acquisition, "time", SimpleNamespace(sleep=pause))
    manager = SimpleNamespace(boot_id="test", should_stop=lambda _: False,
                              request_cancel=lambda _: None)
    acquisition._run(db, manager, parent, ["multisource", "cdp"], ids, launch, 3)
    assert calls == [("multisource", ids), ("cdp", [ids[0]])]
    task = tasks.get_task(db, parent)
    assert task["result"]["counts"] == {"failed": 1, "skipped": 1, "downloaded": 1}
    assert [i["attempts"] for i in tasks.list_items(db, parent)] == [1, 1, 1]
