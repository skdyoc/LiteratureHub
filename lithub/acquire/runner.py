"""框架驱动的获取批次:逐篇调用 chain.fetch(),每个文件都过同一道闸再入库。

这道闸对**每条**链路一视同仁(包括以后 AI 写的),链路代码绕不开:

    链路返回的文件
      → 必须在它的工作目录 data/downloads/p{pid} 里
      → pdfcheck.is_complete          (截断件丢弃)
      → cdp.pdf_matches_document      (不是这一篇就丢弃)
      → managed_v2.land_pdf           (移到 data/library/{标题}.pdf)
      → db.upsert_file / set_status   (pdf_status=available)

所以链路只需要把文件弄到工作目录;伪造的「成功」(没有文件、半截文件、下错的论文)
在这里全部被拦下,不会入库。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from ..connectors.base import NotConfigured
from .base import (CANCELLED, DOWNLOADED, ERROR, INCOMPLETE_PDF, NOT_CONFIGURED,
                   WRONG_DOCUMENT, ChainContext)

#: batch_id -> 进度字典(/api/batch-progress 直接把它摊开返回)
_RUNS: dict[int, dict] = {}
_THREADS: list[threading.Thread] = []
_LOCK = threading.RLock()    # _RUNS 的登记、清理与遍历互斥

_STATUS_MAX = 300          # 写进进度与任务记录的状态串上限
_KEEP_RUNS = 30            # 已结束批次的进度只留最近这么多份(页面可能整夜开着)


def progress(batch_id: int) -> dict | None:
    """批次的进度字典;不是本框架跑的批次返回 None。"""
    st = _RUNS.get(batch_id)
    if not st:
        return None
    out = dict(st)
    # 工作线程还在往 items / sources 里写:拷一份再交出去,序列化时才不会
    # 撞上「遍历期间字典被改」
    out["items"] = dict(st["items"])
    out["sources"] = dict(st["sources"])
    out["rejected"] = list(st["rejected"])
    return out


def _prune() -> None:
    """丢掉太早的、已经结束的批次进度(job id 递增,按键排序即按时间)。"""
    with _LOCK:
        finished = sorted(k for k, v in _RUNS.items() if v.get("state") != "running")
        for key in finished[:-_KEEP_RUNS] if _KEEP_RUNS else finished:
            _RUNS.pop(key, None)


def cancel(batch_id: int) -> bool:
    """请求停止一个批次:正在取的这一篇做完,剩下的不再开始、标为 cancelled。
    不是本框架跑的批次(或已经结束)返回 False。"""
    st = _RUNS.get(batch_id)
    if not st or st.get("state") != "running":
        return False
    st["cancelled"] = True
    return True


def cancel_all() -> None:
    """服务关闭时调用:让每条正在跑的批次在当前这篇结束后停下。"""
    with _LOCK:                      # 拷一份再遍历:请求线程可能正登记新批次
        running = [st for st in _RUNS.values() if st.get("state") == "running"]
    for st in running:
        st["cancelled"] = True


def wait_all(timeout: float = 30.0) -> None:
    """等后台线程结束。关库前必须调用——线程还在用已关闭的 sqlite 连接会让
    解释器直接崩溃(access violation)。"""
    import time as _t
    deadline = _t.time() + timeout
    for th in list(_THREADS):
        remain = max(0.05, deadline - _t.time())
        th.join(remain)
    with _LOCK:
        _THREADS[:] = [th for th in _THREADS if th.is_alive()]


def start(chain, paper_ids, *, cfg, db, skip_group: str,
          convert_hook: Callable[[int], Any] | None = None,
          log: Callable[[str], None] | None = None) -> dict:
    """启动一个 framework 型批次并立即返回。

    链路未配置时抛 NotConfigured(由路由转成 501)——不发一个注定失败的批次。
    """
    ready, why = chain.configured(cfg)
    if not ready:
        raise NotConfigured(chain.NAME, why)

    paper_ids = list(dict.fromkeys(int(p) for p in paper_ids))
    # 资格过滤与 CDP 批次一致:被「记住」的、在归档分组里的,不再交给任何链路
    marked = db.skipped_paper_ids()
    skip_gid = db.group_id_by_name(skip_group) if skip_group else None
    archived = set(db.group_paper_ids(skip_gid)) if skip_gid else set()
    eligible: list[int] = []
    rejected: list[dict] = []
    for pid in paper_ids:
        row = db.paper_row(pid)
        if not row:
            rejected.append({"paper_id": pid, "reason": "not_found"})
        elif row["pdf_status"] == "available":
            rejected.append({"paper_id": pid, "reason": "pdf already available"})
        elif not (row.get("doi") or "").strip():
            rejected.append({"paper_id": pid, "reason": "no doi"})
        elif pid in marked:
            rejected.append({"paper_id": pid, "reason":
                             "已记住:这篇文献需人工获取(在面板可撤销)"})
        elif pid in archived:
            rejected.append({"paper_id": pid, "reason":
                             f"已归档为「{skip_group}」(从该分组移除后可重试)"})
        else:
            eligible.append(pid)

    if not eligible:
        # 没有一篇够格:什么都没发生,就不留任务记录、不占批次号
        # (与 CDP 批次的 _cdp_nothing_to_do 一致)
        return {"batch_id": None, "total": 0, "eligible": [], "rejected": rejected,
                "chain": chain.NAME, "progress": None}

    batch_id = db.create_job("batch_acquire", None, "running",
                             f"chain={chain.NAME} total={len(eligible)} done=0")
    st: dict[str, Any] = {
        "total": len(eligible), "done": 0, "current": None,
        "items": {pid: "queued" for pid in eligible},
        "chain": chain.NAME, "sources": {}, "rejected": rejected,
        "state": "running", "cancelled": False,
    }
    with _LOCK:
        _RUNS[batch_id] = st
    th = threading.Thread(
        target=_run, args=(chain, batch_id, eligible, cfg, db,
                           convert_hook, log),
        daemon=True, name=f"acquire-{chain.NAME}-{batch_id}")
    with _LOCK:
        _THREADS.append(th)
    th.start()
    return {"batch_id": batch_id, "total": len(eligible), "eligible": eligible,
            "rejected": rejected, "chain": chain.NAME,
            "progress": f"/api/batch-progress/{batch_id}"}


def _finish(st: dict, pid: int, status: str) -> None:
    st["items"][pid] = status
    st["done"] += 1          # 已处理篇数(不论成败),进度条因此能走到头


def _snapshot(workdir: Path) -> set[str]:
    return {p.name for p in workdir.iterdir()} if workdir.is_dir() else set()


def _cleanup_new(workdir: Path, before: set[str]) -> None:
    """删掉这次 fetch 期间新出现的文件(半截件),不动工作目录里原有的东西。"""
    try:
        for p in workdir.iterdir():
            if p.name not in before and p.is_file():
                p.unlink(missing_ok=True)
    except OSError:
        pass


def _fail(chain, st: dict, db, pid: int, status: str, reason: str,
          log) -> str:
    text = f"{status}: {reason}"[:_STATUS_MAX] if reason else status
    try:
        db.create_job("acquire", pid, status[:40], text)
    except Exception:
        pass
    if log:
        try:
            log(f"batch #{st['batch_id']} chain {chain.NAME} paper #{pid}: {text}")
        except Exception:
            pass
    return text


def _settle(chain, st: dict, row: dict, result: dict, workdir: Path, cfg, db,
            before: set[str], log) -> str:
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
        return _fail(chain, st, db, pid, status, reason, log)

    raw = result.get("pdf_path")
    path = Path(str(raw)) if raw else None
    if path is not None and not path.is_absolute():
        path = workdir / path        # 相对路径按工作目录理解(链路写文件名就行)
    if path is None or not path.is_file():
        return _fail(chain, st, db, pid, ERROR, "链路报告成功但没有返回文件", log)
    try:
        inside = path.resolve().is_relative_to(workdir.resolve())
    except OSError:
        inside = False
    if not inside:
        # 链路不许把别处的文件(更不许 data/library 里的)当成自己的成果
        return _fail(chain, st, db, pid, ERROR,
                     "链路返回的文件不在本次下载目录内,已忽略", log)

    if not pdfcheck.is_complete(path):
        why = ""
        try:
            why = pdfcheck.describe(path)
        except Exception:
            pass
        path.unlink(missing_ok=True)
        return _fail(chain, st, db, pid, INCOMPLETE_PDF,
                     why or "文件不完整(末尾没有 %%EOF)", log)

    doi = (row.get("doi") or "").strip()
    title = row.get("title") or ""
    if not cdp_mod.pdf_matches_document(path, doi, title):
        path.unlink(missing_ok=True)
        return _fail(chain, st, db, pid, WRONG_DOCUMENT,
                     "下载到的 PDF 内容与这篇的 DOI/题名对不上", log)

    final = mv2.land_pdf(cfg, db, pid, path)        # -> data/library/{title}.pdf
    db.upsert_file(pid, "pdf", final, final.name,
                   sha256_of(final), final.stat().st_size, "")
    db.set_status(pid, pdf_status="available")
    via = str(result.get("via") or chain.NAME)
    st["sources"][pid] = via
    db.create_job("acquire", pid, "done",
                  f"via {chain.NAME}/{via}: {final.name}"[:300])
    return DOWNLOADED


def _run(chain, batch_id: int, pids: list[int], cfg, db,
         convert_hook, log) -> None:
    st = _RUNS[batch_id]
    ctx = ChainContext(
        cfg, db, batch_id, chain=chain,
        is_cancelled=lambda: bool(st.get("cancelled")),
        report=lambda pid, status: st["items"].__setitem__(pid, status))
    try:
        try:
            chain.open_batch(ctx)
        except NotConfigured as e:
            for pid in pids:
                _finish(st, pid, _fail(chain, st, db, pid, NOT_CONFIGURED, str(e), log))
            return
        except Exception as e:
            for pid in pids:
                _finish(st, pid, _fail(chain, st, db, pid, ERROR,
                                       f"链路初始化失败 {type(e).__name__}: {e}", log))
            return

        for pid in pids:
            if ctx.cancelled():
                _finish(st, pid, CANCELLED)
                continue
            st["current"] = pid
            st["items"][pid] = f"fetching: {chain.NAME}"
            row = db.paper_row(pid)
            if not row:
                _finish(st, pid, "not_found")
                continue
            if row["pdf_status"] == "available":    # 跑到一半被别的途径拿到了
                _finish(st, pid, "already_available")
                continue
            # 短路径:出版商/镜像给的文件名可能很长,目录必须短(2026-11-08 SAGE #452)
            workdir = cfg.root / "data" / "downloads" / f"p{pid}"
            before = _snapshot(workdir)
            try:
                workdir.mkdir(parents=True, exist_ok=True)
                result = chain.fetch(row, workdir, ctx) or {}
            except Exception as e:
                result = {"status": "error",
                          "reason": f"{type(e).__name__}: {e}"}
            try:
                status = _settle(chain, st, row, result, workdir, cfg, db, before, log)
            except Exception as e:
                _cleanup_new(workdir, before)
                status = _fail(chain, st, db, pid, ERROR,
                               f"入库失败 {type(e).__name__}: {e}", log)
            _finish(st, pid, status)
            # 与原批量获取一致:已有 MD 的不重复转换
            if (status == DOWNLOADED and convert_hook is not None
                    and db.paper_row(pid)["md_status"] != "available"):
                try:
                    convert_hook(pid)
                except Exception as e:      # 转换失败不影响"PDF 已入库"这个事实
                    db.create_job("acquire", pid, "error",
                                  f"acquire 之后的转换失败 {type(e).__name__}: {e}"[:300])
    finally:
        try:
            chain.close_batch(ctx)
        except Exception as e:
            db.create_job("batch_acquire", batch_id, "error",
                          f"链路收尾出错 {type(e).__name__}: {e}"[:300])
        st["current"] = None
        st["state"] = "done"
        try:
            with db.tx() as c:
                c.execute("UPDATE jobs SET status='done', detail=? WHERE id=?",
                          (f"chain={chain.NAME} total={st['total']} done={st['done']}"
                           + (";cancelled" if st.get("cancelled") else ""),
                           batch_id))
        except Exception:
            pass
        _prune()
