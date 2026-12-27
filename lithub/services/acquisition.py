"""A durable request groups individual source runs, including browser batches."""
from __future__ import annotations

import time
from . import tasks as tasks


EXISTING = "pdf already available"
UNCHECKED = "附件暂时无法核验"


def existing_pdf(db, cfg, row):
    """Return a reason to avoid replacing an existing or unverified document."""
    if row.get("pdf_status") != "available":
        # A human may explicitly mark a preview as incomplete.
        return ""
    from .quality import pdf_health
    check = pdf_health(db, cfg, row["id"])
    if check["status"] == "readable":
        return EXISTING
    if check["status"] == "unchecked":
        return f"{UNCHECKED} · {check['reason']}"
    return ""


def preflight(db, cfg, ids):
    groups = {"eligible": [], "existing": [], "unchecked": [], "missing": []}
    for pid in dict.fromkeys(ids):
        row = db.paper_row(pid)
        if not row:
            groups["missing"].append(pid)
            continue
        reason = existing_pdf(db, cfg, row)
        category = "existing" if reason == EXISTING else "unchecked" if reason else "eligible"
        groups[category].append(pid)
    return {"ok": True, **groups}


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

def _run(db, manager, tid, names, ids, launch, fallback_window=0):
    """Coordinate child batches. One browser lane can overlap one HTTP lane.

    A zero window preserves whole-library source order. In windowed mode
    hand completed failures to the next lane without waiting for a slow peer.
    No queue entry is an attempt until the source worker actually starts.
    """
    from collections import Counter, deque

    if not tasks.start_task(db, tid, manager.boot_id).get("started"):
        return
    history = {pid: [] for pid in ids}
    children, active, finished = [], {}, {}
    queues = [deque() for _ in names]
    queues[0].extend(ids)
    window = min(50, max(0, int(fallback_window))) if len(names) > 1 else 0
    cancelled = inspection = False
    serial = 0

    def publish(batch, pid, item, final=False):
        if pid in batch["done"]:
            return
        index = batch["index"]
        name = names[index]
        status = item.get("status")
        outcome = item.get("outcome") or ""
        reason = item.get("reason") or batch["rejected"].get(pid, "")
        via = item.get("via") or ""
        if not final and status in tasks.ITEM_ACTIVE_STATUSES:
            snapshot = status, outcome, reason, via
            if status != "queued" and batch["mirrored"].get(pid) != snapshot:
                tasks.update_item(db, tid, item_key=str(pid), status=status,
                                  source=name, outcome=outcome, reason=reason,
                                  via=via, started=True)
                batch["mirrored"][pid] = snapshot
            return

        batch["done"].add(pid)
        existing = reason == EXISTING or outcome == "already_available"
        skipped = outcome == "skipped_by_user"
        result = item.get("result") or {}
        saved = (status == "succeeded" and outcome == "downloaded"
                 and bool(result.get("asset_id") or result.get("pdf_path")))
        # CDP publishes a terminal status before it stores the landed asset.
        if not final and status == "succeeded" and outcome == "downloaded" and not saved:
            batch["done"].remove(pid)
            return
        started = not existing and bool(item.get("started_at") or pid in batch["mirrored"]
                                        or item.get("attempts") or saved)
        stopped = cancelled or status == "cancelled"
        disposition = ("downloaded" if saved else "existing" if existing else
                       "skipped" if skipped else "cancelled" if stopped else
                       "blocked" if not started else "failed")
        more = not (saved or existing or skipped or stopped or reason.startswith(UNCHECKED)
                    or index + 1 == len(names))
        outcome = outcome or ("already_available" if existing else "rejected")
        event = dict(source=name, outcome=outcome, reason=reason, via=via,
                     task_id=batch["cid"], started=started, disposition=disposition)
        history[pid].append(event)
        attempts = sum(int(h["started"]) for h in history[pid])
        if disposition == "blocked" and attempts:
            disposition = "failed"
        detail = {"history": history[pid], "disposition": "pending" if more else disposition}
        if saved:
            detail.update({k: result[k] for k in ("asset_id", "link_id") if k in result})
        state = ("queued" if more else "succeeded" if saved or existing else
                 "cancelled" if stopped or skipped else "failed")
        tasks.update_item(db, tid, item_key=str(pid), status=state, started=started,
                          outcome=outcome, reason=reason, source=name, via=via,
                          attempts=attempts, result=detail, finished=not more,
                          event_type="source_attempt" if started else "source_skipped",
                          event_data=event, event_message=f"{name} · {reason or outcome}")
        if more:
            queues[index + 1].append(pid)
        else:
            finished[pid] = disposition

    def lane(index):
        return "browser" if names[index] == "cdp" else "http"

    def describe():
        current = active.get("browser") or active.get("http")
        if not current:
            return
        i = current["index"]
        tasks.update_state(db, tid, {"children": children, "source": names[i],
            "next_source": names[i+1] if i+1 < len(names) else "",
            "batch_id": current["batch_id"], "group_size": len(current["ids"]),
            "active_sources": [names[b["index"]] for b in active.values()]})

    try:
        while active or any(queues):
            if not cancelled and manager.should_stop(tid):
                cancelled = True
            if cancelled:
                for batch in active.values():
                    if not batch.get("cancel_requested"):
                        manager.request_cancel(batch["cid"])
                        batch["cancel_requested"] = True
                if not active:
                    break
            else:
                # Prefer ready fallback work. With legacy scheduling, complete
                # all batches at one source before starting the next.
                candidates = [i for i, q in enumerate(queues) if q]
                if not window:
                    candidates = [] if active else candidates[:1]
                i = next((k for k in reversed(candidates) if lane(k) not in active), None)
                if i is not None:
                    group = [queues[i].popleft() for _ in range(min(len(queues[i]), window or 50))]
                    serial += 1
                    try:
                        result = launch(names[i], group, f"plan-{tid}-{names[i]}-{serial}")
                    except Exception as exc:
                        result = {"rejected": [{"paper_id": pid, "reason": str(exc)[:400]}
                                               for pid in group]}
                    cid = result.get("task_id")
                    batch = dict(index=i, ids=group, cid=cid, batch_id=result.get("batch_id"),
                                 rejected={r["paper_id"]: r["reason"] for r in result.get("rejected", [])},
                                 done=set(), mirrored={})
                    if cid:
                        children.append(cid)
                        active[lane(i)] = batch
                        describe()
                    for pid in group:
                        if not cid or pid in batch["rejected"]:
                            publish(batch, pid, {}, final=True)
                    if not cid:
                        continue
            for key, batch in list(active.items()):
                child = tasks.get_task(db, batch["cid"])
                final = child["status"] not in tasks.ACTIVE_STATUSES
                if final:
                    inspection |= bool(child.get("inspection_required"))
                    cancelled |= child["status"] == "cancelled"
                items = {row["paper_id"]: row for row in tasks.list_items(db, batch["cid"])}
                for pid in batch["ids"]:
                    if final or pid in items:
                        publish(batch, pid, items.get(pid, {}), final)
                if final:
                    del active[key]
                    describe()
            if active:
                time.sleep(0.25)
        if cancelled:
            for pid in ids:
                if pid not in finished:
                    finished[pid] = "cancelled"
                    tasks.update_item(db, tid, item_key=str(pid), status="cancelled",
                                      finished=True, active=False, result={
                                          "history": history[pid], "disposition": "cancelled"})
        if len(finished) != len(ids):
            raise RuntimeError("任务结束时仍有文献未处理")
        counts = Counter(finished.values())
        tasks.update_state(db, tid, {"active_sources": [], "next_source": "", "batch_id": None})
        tasks.finish_task(db, tid, cancelled=cancelled, worker_id=manager.boot_id,
                          inspection_required=inspection,
                          result={"children": children, "counts": dict(counts),
                                  "downloaded": counts["downloaded"]})
    except Exception as exc:
        for batch in active.values():
            manager.request_cancel(batch["cid"])
        tasks.finish_task(db, tid, "failed", worker_id=manager.boot_id,
                          error_message=str(exc)[:500], error_code="ACQUIRE_PLAN_FAILED",
                          result={"children": children})
