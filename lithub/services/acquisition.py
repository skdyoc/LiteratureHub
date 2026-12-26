"""A durable request groups individual source runs, including browser batches."""
from __future__ import annotations

import time
from . import tasks as tasks


def start_plan(db, manager, names, ids, launch, *, created_by,
               convert=False, key=None, retry_of=None, fallback_window=0):
    ids = list(dict.fromkeys(ids))
    if not ids or len(ids) > 500 or not names or len(set(names)) != len(names):
        raise tasks.TaskInvalid("请选择 1 至 500 篇文献和不重复的获取来源")
    missing = [pid for pid in ids if not db.paper_row(pid)]
    if missing:
        raise tasks.TaskInvalid(f"文献不存在 {missing}")
    params = {"paper_ids": ids, "chains": names, "convert": convert}
    parent, reused = tasks.create_task(
        db, task_type="acquire_plan", params=params,
        items=[dict(item_key=str(pid), paper_id=pid, item_type="paper") for pid in ids],
        idempotency_key=key, created_by=created_by, retry_of_task_id=retry_of,
        requires_inspection="cdp" in names)
    tid = parent["id"]
    if not reused:
        manager.spawn(tid, _run, args=(db, manager, tid, names, ids, launch, fallback_window),
                      name=f"acquisition-{tid}")
    return {"task_id": tid, "batch_id": None, "total": len(ids), "eligible": ids,
            "rejected": [], "chains": names, "state": parent["status"], "reused": reused}

def _groups(names, ids, pending, fallback_window):
    """Keep each child within its limit. Re-evaluate eligibility after each source."""
    size = min(50, max(0, int(fallback_window))) if len(names) > 1 else 0
    span = size or len(ids) or 1
    for start in range(0, len(ids), span):
        window = ids[start:start + span]
        for index in range(len(names)):
            remaining = [pid for pid in window if pid in pending]
            for pos in range(0, len(remaining), 50):
                yield index, start + pos, remaining[pos:pos + 50]


def _run(db, manager, tid, names, ids, launch, fallback_window=0):
    if not tasks.start_task(db, tid, manager.boot_id).get("started"):
        return
    history = {pid: [] for pid in ids}
    pending = list(ids)
    children = []
    cancelled = False
    inspection = False
    try:
        for index, offset, group in _groups(names, ids, pending, fallback_window):
            name = names[index]
            next_name = names[index + 1] if index + 1 < len(names) else ""
            if manager.should_stop(tid):
                cancelled = True
                break
            try:
                tasks.update_state(db, tid, {"source": name, "next_source": next_name,
                                             "group_size": len(group), "batch_id": None})
                result = launch(name, group, f"plan-{tid}-{name}-{offset}")
            except Exception as exc:
                result = {"rejected": [{"paper_id": pid, "reason": str(exc)[:400]}
                                       for pid in group]}
            reasons = {r["paper_id"]: r["reason"] for r in result.get("rejected", [])}
            cid = result.get("task_id")
            completed = set()
            mirrored = {}

            def publish(pid, item, *, final=False):
                if pid in completed:
                    return
                child_status = item.get("status")
                if cancelled and (child_status in (None, "queued") or
                                  (child_status == "cancelled" and not item.get("started_at"))):
                    # No attempt was made on an item still waiting for the worker.
                    return
                outcome = item.get("outcome") or ""
                reason = item.get("reason") or reasons.get(pid, "")
                via = item.get("via") or ""
                if not final and child_status in tasks.ITEM_ACTIVE_STATUSES:
                    snapshot = child_status, outcome, reason, via
                    if child_status != "queued" and mirrored.get(pid) != snapshot:
                        tasks.update_item(db, tid, item_key=str(pid), status=child_status,
                                          source=name, outcome=outcome, reason=reason,
                                          via=via, started=True)
                        mirrored[pid] = snapshot
                    return
                success = (db.paper_row(pid) or {}).get("pdf_status") == "available"
                outcome = outcome or ("available" if success else "rejected")
                attempt = dict(source=name, outcome=outcome, reason=reason, via=via, task_id=cid)
                history[pid].append(attempt)
                if success or outcome == "skipped_by_user":
                    pending.remove(pid)
                stopped = cancelled or child_status == "cancelled"
                done = success or pid not in pending or name == names[-1] or stopped
                status = ("succeeded" if success else "cancelled" if stopped
                          else "failed" if done else "queued")
                tasks.update_item(db, tid, item_key=str(pid), status=status, started=bool(item),
                                  outcome=outcome, reason=reason, source=name, via=via,
                                  increment_attempts=True, result={"history": history[pid]},
                                  finished=done, event_type="source_attempt", event_data=attempt,
                                  event_message=f"{name} · {reason or outcome}")
                completed.add(pid)

            items = {}
            if cid:
                children.append(cid)
                tasks.update_state(db, tid, {"children": children, "source": name,
                                              "batch_id": result.get("batch_id")})
                for pid in group:
                    if pid in reasons:
                        publish(pid, {}, final=True)
                while True:
                    child = tasks.get_task(db, cid)
                    if child["status"] not in tasks.ACTIVE_STATUSES:
                        break
                    if not cancelled and manager.should_stop(tid):
                        manager.request_cancel(cid)
                        cancelled = True
                    for row in tasks.list_items(db, cid):
                        if row["paper_id"] in group:
                            publish(row["paper_id"], row)
                    time.sleep(0.25)
                items = {it["paper_id"]: it for it in tasks.list_items(db, cid)}
                inspection |= bool(child.get("inspection_required"))
                cancelled |= child["status"] == "cancelled"
            for pid in group:
                publish(pid, items.get(pid, {}), final=True)
            if cancelled:
                break
        if cancelled:
            for row in tasks.list_items(db, tid):
                if row["status"] in tasks.ITEM_ACTIVE_STATUSES:
                    tasks.update_item(db, tid, item_id=row["id"], status="cancelled",
                                      finished=True, active=False)
        tasks.finish_task(db, tid, cancelled=cancelled, worker_id=manager.boot_id,
                          inspection_required=inspection, result={"children": children})
    except Exception as exc:
        tasks.finish_task(db, tid, "failed", worker_id=manager.boot_id,
                          error_message=str(exc)[:500], error_code="ACQUIRE_PLAN_FAILED",
                          result={"children": children})
