"""框架驱动的获取批次:逐篇调用 chain.fetch(),每个文件都过同一道闸再入库。

2.0-b2: 批次状态不再放进程内字典 —— 持久化为一个 ``acquire`` 任务
(``tasks``/``task_items``/``task_events``/``task_artifacts``),租约/心跳/
恢复/取消/幂等/冲突/清理由 :mod:`lithub.task_manager` 与
:mod:`lithub.services.tasks` 管理。本模块只负责逐篇执行与统一过闸:

    链路返回的文件
      → 必须在它的任务工作目录 ``data/tasks/t{task_id}/p{pid}`` 里
      → pdfcheck.is_complete          (截断件丢弃)
      → cdp.pdf_matches_document      (不是这一篇就丢弃)
      → AssetStore.redownload         (v2: data/library/{asset_id}.pdf；v1 旧路径)
      → 状态刷新 / 审计 job           (pdf_status=available)

失败清理只删除任务临时目录里本次新出现的文件;最终资产、manifest 与原始
文献永不触碰。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..connectors.base import NotConfigured
from ..services import tasks as task_service
from ..task_manager import resolve_manager
from .base import (CANCELLED, DOWNLOADED, ERROR, INCOMPLETE_PDF, NOT_CONFIGURED,
                   WRONG_DOCUMENT, ChainContext)

_STATUS_MAX = 300

_UNSET = object()


# ------------------------------------------------------------------ helpers

def _db_or_ctx(db=None):
    if db is not None:
        return db
    try:
        from ..core.bootstrap import current_context
        ctx = current_context()
        return ctx.db if ctx is not None and not ctx.closed else None
    except Exception:
        return None


def _manager(cfg, db):
    return resolve_manager(cfg=cfg, db=db, root=getattr(cfg, "root", None))


def _state(db, task_id: int) -> dict:
    return task_service.get_task(db, task_id)["state"]


def _mutate(db, task_id: int, mutator, *, item_kwargs: dict | None = None,
            event_type: str | None = None, event_message: str = "",
            event_level: str = "info", event_data: Any = None) -> dict:
    """Mutate progress state and (optionally) one task item in one tx."""
    def _in_tx(c, row, state, res):
        if item_kwargs:
            try:
                task_service.update_item(db, task_id, **item_kwargs)
            except Exception:
                pass

    state, _ = task_service.mutate_state(
        db, task_id, mutator, event_type=event_type,
        event_message=event_message, event_level=event_level,
        event_data=event_data, in_tx=_in_tx)
    return state


def _cleanup_new(workdir: Path, before: set[str]) -> None:
    """删掉这次 fetch 期间新出现的文件(半截件),不动工作目录里原有的东西。"""
    try:
        for p in workdir.iterdir():
            if p.name not in before and p.is_file():
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _snapshot(workdir: Path) -> set[str]:
    return {p.name for p in workdir.iterdir()} if workdir.is_dir() else set()


def _progress_from_task(task: dict) -> dict:
    st = dict(task.get("state") or {})
    out = {
        "batch_id": task.get("legacy_job_id") or task["id"],
        "task_id": task["id"],
        "task_status": task["status"],
        "total": int(st.get("total") or 0),
        "done": int(st.get("done") or 0),
        "current": st.get("current"),
        "items": dict(st.get("items") or {}),
        "chain": st.get("chain") or "",
        "sources": dict(st.get("sources") or {}),
        "rejected": list(st.get("rejected") or []),
        "cancelled": bool(st.get("cancelled") or task.get("cancel_requested")
                          or task["status"] == "cancelled"),
        "state": "running" if task["status"] in task_service.ACTIVE_STATUSES else "done",
        "interrupted": task["status"] == "interrupted",
        "inspection_required": bool(task.get("inspection_required")),
    }
    if st.get("error"):
        out["error"] = st["error"]
    if "unstarted" in st:
        out["unstarted"] = st["unstarted"]
    return out


def progress(batch_id: int, *, db=None) -> dict | None:
    """批次的进度字典;不是本框架跑的批次返回 None。"""
    db = _db_or_ctx(db)
    if db is None:
        return None
    try:
        task = task_service.resolve_task(db, int(batch_id))
    except Exception:
        return None
    if not task or task["task_type"] != "acquire":
        return None
    out = _progress_from_task(task)
    # delivery must be a private copy (mutating it never changes state)
    out["items"] = dict(out["items"])
    out["sources"] = dict(out["sources"])
    out["rejected"] = list(out["rejected"])
    return out


def cancel(batch_id: int, *, cfg=None, db=None) -> bool:
    """请求停止一个批次:正在取的这一篇做完,剩下的不再开始、标为 cancelled。
    不是本框架跑的批次(或已经结束)返回 False。"""
    db = _db_or_ctx(db)
    if db is None:
        return False
    try:
        task = task_service.resolve_task(db, int(batch_id))
    except Exception:
        return False
    if not task or task["task_type"] != "acquire":
        return False
    if task["status"] not in task_service.ACTIVE_STATUSES:
        return False
    manager = _manager(cfg, db)
    try:
        res = manager.request_cancel(int(task["id"]))
    except Exception:
        return False
    return bool(res.get("ok"))


def cancel_all() -> None:
    """服务关闭时调用:让每条正在跑的批次在当前这篇结束后停下。"""
    try:
        from ..core.bootstrap import current_context
        ctx = current_context()
    except Exception:
        ctx = None
    if ctx is not None and not getattr(ctx, "closed", False):
        try:
            ctx.task_manager.cancel_all()
            return
        except Exception:
            pass


def wait_all(timeout: float = 30.0) -> None:
    """等后台线程结束。关库前必须调用——线程还在用已关闭的 sqlite 连接会让
    解释器直接崩溃(access violation)。"""
    try:
        from ..core.bootstrap import current_context
        ctx = current_context()
    except Exception:
        ctx = None
    if ctx is not None and not getattr(ctx, "closed", False):
        try:
            ctx.task_manager.wait_all(timeout)
        except Exception:
            pass


def _eligibility(db, paper_ids: list[int], skip_group: str, cfg=None
                 ) -> tuple[list[int], list[dict]]:
    from ..services.acquisition import existing_pdf
    # CDP 的跳过记录和无权限分组只约束出版商浏览器。保留旧调用签名。
    eligible: list[int] = []
    rejected: list[dict] = []
    for pid in paper_ids:
        row = db.paper_row(pid)
        if not row:
            rejected.append({"paper_id": pid, "reason": "not_found"})
        elif (reason := existing_pdf(db, cfg, row)):
            rejected.append({"paper_id": pid, "reason": reason})
        elif not (row.get("doi") or "").strip():
            rejected.append({"paper_id": pid, "reason": "no doi"})
        else:
            eligible.append(pid)
    return eligible, rejected


def start(chain, paper_ids, *, cfg, db, skip_group: str,
          convert_hook: Callable[[int], Any] | None = None,
          log: Callable[[str], None] | None = None,
          idempotency_key: str | None = None,
          created_by: str = "") -> dict:
    """启动一个 framework 型批次并立即返回(创建持久任务后由后台线程执行)。

    链路未配置时抛 NotConfigured(由路由转成 501)——不发一个注定失败的批次。
    """
    ready, why = chain.configured(cfg)
    if not ready:
        raise NotConfigured(chain.NAME, why)

    paper_ids = list(dict.fromkeys(int(p) for p in paper_ids))
    idem_params = {"chain": chain.NAME, "paper_ids": paper_ids,
                   "convert": bool(convert_hook is not None)}
    if idempotency_key:
        existing = task_service.lookup_idempotent(
            db, task_type="acquire", idempotency_key=idempotency_key,
            params=idem_params)
        if existing is not None:
            prog = _progress_from_task(existing)
            items = task_service.list_items(db, int(existing["id"]))
            elig = [int(it["paper_id"]) for it in items
                    if it.get("paper_id") is not None]
            batch_id = existing.get("legacy_job_id") or existing["id"]
            return {"batch_id": batch_id, "total": prog["total"],
                    "eligible": elig, "rejected": prog["rejected"],
                    "chain": chain.NAME,
                    "progress": f"/api/batch-progress/{batch_id}",
                    "task_id": int(existing["id"]), "reused": True,
                    "state": existing["status"]}
    eligible, rejected = _eligibility(db, paper_ids, skip_group, cfg)
    if not eligible:
        # 没有一篇够格:什么都没发生,不留任务记录、不占批次号
        return {"batch_id": None, "total": 0, "eligible": [], "rejected": rejected,
                "chain": chain.NAME, "progress": None}

    manager = _manager(cfg, db)
    st: dict[str, Any] = {
        "total": len(eligible), "done": 0, "current": None,
        "items": {str(pid): "queued" for pid in eligible},
        "chain": chain.NAME, "sources": {}, "rejected": rejected,
        "state": "running", "cancelled": False,
    }
    task, reused = task_service.create_task(
        db, task_type="acquire", params=idem_params,
        items=[{"item_key": str(pid), "paper_id": pid, "item_type": "paper"}
               for pid in eligible],
        idempotency_key=idempotency_key, created_by=created_by,
        legacy_job={"kind": "batch_acquire", "status": "running",
                    "detail": f"chain={chain.NAME} total={len(eligible)} done=0",
                    "state": st})
    task_id = int(task["id"])
    batch_id = task.get("legacy_job_id") or task_id
    if reused:
        prog = _progress_from_task(task)
        items = task_service.list_items(db, task_id)
        elig = [int(it["paper_id"]) for it in items
                if it.get("paper_id") is not None]
        return {"batch_id": batch_id, "total": prog["total"], "eligible": elig,
                "rejected": prog["rejected"], "chain": chain.NAME,
                "progress": f"/api/batch-progress/{batch_id}",
                "task_id": task_id, "reused": True, "state": task["status"]}
    launch_task(task_id, chain, cfg, db, skip_group=skip_group,
                convert_hook=convert_hook, log=log, manager=manager)
    return {"batch_id": batch_id, "total": len(eligible), "eligible": eligible,
            "rejected": rejected, "chain": chain.NAME,
            "progress": f"/api/batch-progress/{batch_id}",
            "task_id": task_id}


def launch_task(task_id: int, chain, cfg, db, *, skip_group: str = "",
                convert_hook: Callable[[int], Any] | None = None,
                log: Callable[[str], None] | None = None,
                manager=None) -> None:
    """Spawn (or resume) the worker for an existing queued acquire task.

    Retry copies the original items (including their stable idempotency
    keys) into a new queued task and calls this again.
    """
    manager = manager or _manager(cfg, db)
    task = task_service.get_task(db, int(task_id))
    batch_id = task.get("legacy_job_id") or int(task_id)
    params = task.get("params") or {}
    items = task_service.list_items(db, int(task_id))
    pids = [int(it["paper_id"]) for it in items if it.get("paper_id") is not None]
    chain_name = params.get("chain") or chain.NAME
    manager.spawn(
        int(task_id), _run,
        args=(chain, int(task_id), batch_id, pids, cfg, db, convert_hook, log,
              manager, skip_group),
        name=f"acquire-{chain_name}-{batch_id}")


def _fail(db, task_id: int, chain, pid: int, status: str, reason: str,
          log, *, batch_label: int | None = None) -> str:
    text = f"{status}: {reason}"[:_STATUS_MAX] if reason else status
    try:
        db.create_job("acquire", pid, status[:40], text)
    except Exception:
        pass
    if log:
        try:
            label = batch_label if batch_label is not None else task_id
            log(f"batch #{label} chain {chain.NAME} paper #{pid}: {text}")
        except Exception:
            pass
    return text


def _settle(chain, task_id: int, row: dict, result: dict, workdir: Path,
            cfg, db, before: set[str], log, item_id: int | None,
            item_idem_key: str, *, batch_label: int | None = None) -> dict:
    """过闸:链路说「拿到了」不算数,文件过了校验并入库才算。"""
    from .. import managed_v2 as mv2
    from .. import pdfcheck
    from ..connectors import cdp as cdp_mod
    from ..importer import sha256_of

    pid = int(row["id"])
    status = str(result.get("status") or ERROR).strip()
    reason = str(result.get("reason") or "").strip()
    if status != DOWNLOADED:
        _cleanup_new(workdir, before)
        return {"display": _fail(db, task_id, chain, pid, status, reason, log, batch_label=batch_label),
                "status": "failed", "outcome": status, "reason": reason}
    raw = result.get("pdf_path")
    path = Path(str(raw)) if raw else None
    if path is not None and not path.is_absolute():
        path = workdir / path
    if path is None or not path.is_file():
        _cleanup_new(workdir, before)
        return {"display": _fail(db, task_id, chain, pid, ERROR,
                                 "链路报告成功但没有返回文件", log,
                                 batch_label=batch_label),
                "status": "failed", "outcome": ERROR}
    try:
        inside = path.resolve().is_relative_to(workdir.resolve())
    except OSError:
        inside = False
    if not inside:
        return {"display": _fail(db, task_id, chain, pid, ERROR,
                                 "链路返回的文件不在本次下载目录内,已忽略", log,
                                 batch_label=batch_label),
                "status": "failed", "outcome": ERROR}
    if not pdfcheck.is_complete(path):
        why = ""
        try:
            why = pdfcheck.describe(path)
        except Exception:
            pass
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"display": _fail(db, task_id, chain, pid, INCOMPLETE_PDF,
                                 why or "文件不完整(末尾没有 %%EOF)", log,
                                 batch_label=batch_label),
                "status": "failed", "outcome": INCOMPLETE_PDF, "reason": why}
    doi = (row.get("doi") or "").strip()
    title = row.get("title") or ""
    if not cdp_mod.pdf_matches_document(path, doi, title):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return {"display": _fail(db, task_id, chain, pid, WRONG_DOCUMENT,
                                 "下载到的 PDF 内容与这篇的 DOI/题名对不上", log,
                                 batch_label=batch_label),
                "status": "failed", "outcome": WRONG_DOCUMENT}
    try:
        task_service.add_artifact(
            db, task_id, item_id=item_id, kind="pdf", scope="task_temp",
            label="source.pdf", path=path, paper_id=pid)
    except Exception:
        pass
    if db.is_v2:
        from ..asset_store import AssetStore
        res = AssetStore(cfg, db).redownload(
            paper_id=pid, source_path=path,
            source_ref=str(result.get("via") or chain.NAME),
            idempotency_key=f"acquire:{chain.NAME}:{item_idem_key}",
            caller_id="acquire-runner")
        final = Path(str(res.get("origin_path") or res["path"]))
    else:
        final = mv2.land_pdf(cfg, db, pid, path)
        db.upsert_file(pid, "pdf", final, final.name,
                       sha256_of(final), final.stat().st_size, "")
        db.set_status(pid, pdf_status="available")
        res = {"asset_id": None, "link_id": None}
    via = str(result.get("via") or chain.NAME)
    try:
        task_service.add_artifact(
            db, task_id, item_id=item_id, kind="pdf", scope="final_asset",
            label=final.name, path=final, asset_id=res.get("asset_id"),
            link_id=res.get("link_id"), paper_id=pid)
    except Exception:
        pass
    db.create_job("acquire", pid, "done",
                  f"via {chain.NAME}/{via}: {final.name}"[:300])
    return {"display": DOWNLOADED, "status": "succeeded",
            "outcome": DOWNLOADED, "via": via,
            "result": {"pdf_path": str(final),
                       "asset_id": res.get("asset_id"),
                       "link_id": res.get("link_id"), "via": via}}


def _run(chain, task_id: int, batch_id: int, pids: list[int], cfg, db,
         convert_hook, log, manager, skip_group: str = "") -> None:
    started = task_service.start_task(db, int(task_id), manager.boot_id)
    if not started.get("started"):
        return
    temp_root = task_service.task_temp_root(cfg.root, int(task_id))
    st: dict[str, Any] = dict(task_service.get_task(db, int(task_id))["state"])

    def _set_item(pid: int, display: str, item_status: str, *,
                  outcome: str | None = None, reason: str = "",
                  via: str | None = None, result: dict | None = None,
                  current: Any = _UNSET, increment: bool = True,
                  event_type: str | None = None,
                  event_message: str = "",
                  event_level: str = "info") -> None:
        def mut(state):
            state.setdefault("items", {})[str(pid)] = display
            if current is not _UNSET:
                state["current"] = current
            if increment:
                state["done"] = int(state.get("done") or 0) + 1

        upd: dict[str, Any] = {
            "item_key": str(pid), "status": item_status,
            "outcome": outcome if outcome is not None else display,
            "finished": item_status not in task_service.ITEM_ACTIVE_STATUSES,
        }
        if event_type == "item_started":
            upd["started"] = True
            upd["increment_attempts"] = True
        if reason:
            upd["reason"] = reason
        if via:
            upd["via"] = via
        if result is not None:
            upd["result"] = result
        if event_type:
            upd["event_type"] = event_type
            upd["event_message"] = event_message
            upd["event_level"] = event_level
            upd["event_data"] = {"paper_id": pid, "outcome": upd["outcome"],
                                 "status": item_status}
        _mutate(db, int(task_id), mut, item_kwargs=upd,
                event_type=event_type, event_message=event_message,
                event_level=event_level,
                event_data=({"paper_id": pid, "outcome": upd["outcome"],
                             "status": item_status} if event_type else None))
        st.clear()
        st.update(_state(db, int(task_id)))

    def _report(pid: int, status: str) -> None:
        # live status hint from a chain (does not increment done)
        def mut(state):
            state.setdefault("items", {})[str(pid)] = status

        _mutate(db, int(task_id), mut,
                item_kwargs={"item_key": str(pid), "status": "running",
                             "outcome": status, "started": True})

    ctx = ChainContext(
        cfg, db, batch_id, chain=chain,
        is_cancelled=lambda: manager.should_stop(int(task_id)),
        report=_report, task_id=int(task_id), manager=manager,
        temp_root=temp_root)
    aborted = False
    st["cancelled"] = False
    error_text: str | None = None
    try:
        try:
            try:
                chain.open_batch(ctx)
            except NotConfigured as e:
                for pid in pids:
                    display = _fail(db, int(task_id), chain, pid, NOT_CONFIGURED,
                                    str(e), log, batch_label=batch_id)
                    _set_item(pid, display, "failed", outcome=NOT_CONFIGURED,
                              reason=str(e), current=None)
                return
            except Exception as e:
                for pid in pids:
                    display = _fail(db, int(task_id), chain, pid, ERROR,
                                    f"链路初始化失败 {type(e).__name__}: {e}", log,
                                    batch_label=batch_id)
                    _set_item(pid, display, "failed", outcome=ERROR,
                              reason=f"链路初始化失败 {type(e).__name__}: {e}",
                              current=None)
                return

            for idx, pid in enumerate(pids):
                cp = manager.checkpoint(int(task_id))
                if cp.get("stop"):
                    if cp.get("reason") in ("terminal", "lost", "missing"):
                        aborted = True
                        return
                    st["cancelled"] = True
                    for rest in pids[idx:]:
                        _set_item(rest, CANCELLED, "cancelled",
                                  outcome=CANCELLED,
                                  reason="cancelled before start", current=None)
                    break
                row = db.paper_row(pid)
                if not row:
                    _set_item(pid, "not_found", "failed", outcome="not_found",
                              reason="paper not found", current=None)
                    continue
                from ..services.acquisition import existing_pdf, EXISTING
                blocked = existing_pdf(db, cfg, row)
                if blocked:
                    found = blocked == EXISTING
                    outcome = "already_available" if found else "unverified"
                    _set_item(pid, outcome, "succeeded" if found else "failed",
                              outcome=outcome, reason=blocked, current=None,
                              result={"disposition": "existing" if found else "blocked"})
                    continue
                _set_item(pid, f"fetching: {chain.NAME}", "running",
                          outcome=f"fetching: {chain.NAME}", current=pid,
                          increment=False, event_type="item_started",
                          event_message=f"fetching paper {pid}")
                workdir = temp_root / f"p{pid}"
                before = _snapshot(workdir)
                try:
                    workdir.mkdir(parents=True, exist_ok=True)
                    result = chain.fetch(row, workdir, ctx) or {}
                except Exception as e:
                    result = {"status": "error",
                              "reason": f"{type(e).__name__}: {e}"}
                cp = manager.checkpoint(int(task_id))
                if cp.get("stop") and cp.get("reason") in ("terminal", "lost",
                                                           "missing"):
                    _cleanup_new(workdir, before)
                    aborted = True
                    return
                item_row = db._conn.execute(
                    "SELECT id, idempotency_key FROM task_items WHERE task_id=? "
                    "AND item_key=?", (int(task_id), str(pid))).fetchone()
                item_id = int(item_row["id"]) if item_row else None
                item_idem_key = (str(item_row["idempotency_key"])
                                 if item_row else f"acquire:{task_id}:{pid}")
                try:
                    settled = _settle(chain, int(task_id), row, result, workdir,
                                      cfg, db, before, log, item_id,
                                      item_idem_key, batch_label=batch_id)
                except Exception as e:
                    _cleanup_new(workdir, before)
                    display = _fail(db, int(task_id), chain, pid, ERROR,
                                    f"入库失败 {type(e).__name__}: {e}", log,
                                    batch_label=batch_id)
                    settled = {"display": display, "status": "failed",
                               "outcome": ERROR,
                               "reason": f"入库失败 {type(e).__name__}: {e}"}
                via = settled.get("via")
                if via:
                    def mut_src(state, _pid=str(pid), _via=via):
                        state.setdefault("sources", {})[_pid] = _via

                    _mutate(db, int(task_id), mut_src)
                _set_item(pid, settled["display"], settled["status"],
                          outcome=settled.get("outcome"),
                          reason=settled.get("reason") or "",
                          via=via, result=settled.get("result"),
                          current=None,
                          event_type=("item_succeeded"
                                      if settled["status"] == "succeeded"
                                      else "item_failed"),
                          event_message=f"paper {pid}: {settled['status']} "
                                        f"{settled.get('outcome') or ''}".strip(),
                          event_level=("info" if settled["status"] == "succeeded"
                                       else "warn"))
                if (settled["status"] == "succeeded"
                        and settled.get("outcome") == DOWNLOADED
                        and convert_hook is not None
                        and db.paper_row(pid)["md_status"] != "available"):
                    try:
                        convert_hook(pid)
                    except Exception as e:
                        try:
                            db.create_job(
                                "acquire", pid, "error",
                                f"acquire 之后的转换失败 {type(e).__name__}: {e}"[:300])
                        except Exception:
                            pass
        except Exception as e:
            error_text = f"批次中断 {type(e).__name__}: {e}"[:_STATUS_MAX]
    finally:
        close_err = None
        try:
            chain.close_batch(ctx)
        except Exception as e:
            close_err = f"链路收尾出错 {type(e).__name__}: {e}"[:_STATUS_MAX]
        if error_text and close_err:
            err = "; ".join([error_text, close_err])
        else:
            err = error_text or close_err
        if not aborted:
            try:
                cur_task = task_service.get_task(db, int(task_id))
                if cur_task["status"] in task_service.TERMINAL_STATUSES:
                    aborted = True
            except Exception:
                pass
        if aborted:
            if err and log:
                try:
                    log(f"batch #{task_id} {err}")
                except Exception:
                    pass
            return
        st_now = _state(db, int(task_id))
        st_now["current"] = None
        counts = list(st_now.get("items", {}).values())
        unstarted = counts.count(CANCELLED) + counts.count("queued")
        detail = (f"chain={chain.NAME} total={st_now.get('total', len(pids))} "
                  f"done={st_now.get('done', 0)} "
                  f"downloaded={counts.count(DOWNLOADED)} unstarted={unstarted}"
                  + (";cancelled" if st_now.get("cancelled") else "")
                  + (f";{err}" if err else ""))
        if err:
            st_now["error"] = err
        st_now["unstarted"] = unstarted
        st_now["state"] = "done"
        try:
            task_service.update_state(db, int(task_id), st_now, merge=False)
        except Exception:
            pass
        items = task_service.list_items(db, int(task_id))
        cancelled_flag = bool(st_now.get("cancelled"))
        try:
            task_now = task_service.get_task(db, int(task_id))
            cancelled_flag = cancelled_flag or bool(task_now.get("cancel_requested"))
        except Exception:
            task_now = {}
        if err:
            final_status = "failed"
            code, msg = "CHAIN_ERROR", err
            job_status = "error"
        elif cancelled_flag:
            final_status = "cancelled"
            code, msg = "", ""
            job_status = "done"
        else:
            final_status = task_service.derive_terminal_status(items)
            code, msg = "", ""
            job_status = "done"
        result = {
            "chain": chain.NAME,
            "total": int(st_now.get("total") or len(pids)),
            "done": int(st_now.get("done") or 0),
            "downloaded": counts.count(DOWNLOADED),
            "sources": dict(st_now.get("sources") or {}),
            "rejected": list(st_now.get("rejected") or []),
            "cancelled": cancelled_flag,
            "error": err or "",
        }
        fin = task_service.finish_task(
            db, int(task_id), final_status, result=result,
            worker_id=manager.boot_id, error_code=code,
            error_message=msg, cancelled=cancelled_flag,
            event_level="info" if final_status in ("succeeded", "cancelled") else "error",
            sync_job_status=job_status, sync_job_detail=detail)
        if fin.get("ok"):
            try:
                man = task_service.write_manifest(db, int(task_id), cfg.root)
                if man.get("ok"):
                    task_service.add_artifact(
                        db, int(task_id), kind="manifest", scope="manifest",
                        label="manifest.json", path=man["path"],
                        sha256=man["sha256"], size=man["size"])
            except Exception:
                pass
        if err and log:
            try:
                log(f"batch #{batch_id} {err}")
            except Exception:
                pass
