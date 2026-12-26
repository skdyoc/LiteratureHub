"""Runtime task manager: leases, heartbeat, local worker handles, recovery.

Persistent state lives in the ``tasks``/``task_items``/``task_events``/
``task_artifacts`` tables (see :mod:`lithub.services.tasks`).  This module owns
only the process-local runtime handles (worker threads and wake-up events),
started/stopped by the unique :class:`~lithub.core.bootstrap.AppContext`.

Rules enforced here:

* heartbeat every 15s renews the 60s lease of this boot's running tasks;
  a task that fails to renew is marked locally ``lost`` so its next
  checkpoint stops instead of writing over a recovered task;
* recovery (write bootstrap) only touches tasks whose lease expired and
  whose worker is confirmed dead; local live workers and a lock holder
  matching the task's boot id are never preempted;
* no method here starts a task automatically after recovery.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Callable

from .services import tasks as task_service


class TaskManager:
    """Runtime companion of the persistent task center (``available=True``)."""

    available = True

    def __init__(self, ctx=None, *, cfg=None, db=None, boot_id: str | None = None,
                 root: Path | str | None = None):
        self.ctx = ctx
        self._cfg = cfg
        self._db = db
        self._boot_id = boot_id
        self._root = Path(root) if root is not None else None
        self._lock = threading.RLock()
        self._events: dict[int, threading.Event] = {}
        self._threads: dict[int, list[threading.Thread]] = {}
        self._active_ids: set[int] = set()
        self._lost: set[int] = set()
        self._stop = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._started = False
        self.closed = False
        self.heartbeat_interval: float | None = None
        self.last_recovery: list[dict] = []
        self.last_heartbeat_error: str = ""
        self.recovery_skipped: str = ""

    # ------------------------------------------------------------ bindings
    @property
    def cfg(self):
        if self._cfg is not None:
            return self._cfg
        if self.ctx is not None:
            return self.ctx.cfg
        return None

    @property
    def db(self):
        if self._db is not None:
            return self._db
        if self.ctx is not None:
            return self.ctx.db
        return None

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        if self.ctx is not None:
            return Path(self.ctx.root)
        cfg = self.cfg
        return Path(getattr(cfg, "root", Path.cwd()))

    @property
    def boot_id(self) -> str:
        if self._boot_id:
            return self._boot_id
        if self.ctx is not None:
            return str(self.ctx.boot_id)
        return "standalone"

    @property
    def read_only(self) -> bool:
        db = self.db
        return bool(db is None or getattr(db, "read_only", False))

    # ----------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Write bootstrap hook: recover stale tasks, then start heartbeat."""
        if self._started:
            return
        self._started = True
        db = self.db
        if db is not None and not getattr(db, "read_only", False):
            try:
                self.last_recovery = self.recover()
            except Exception as e:          # missing tables / corrupt db: honest
                self.recovery_skipped = f"{type(e).__name__}: {e}"
                self.last_recovery = []
            self._start_heartbeat()

    def _start_heartbeat(self) -> None:
        if self._heartbeat_thread is not None and self._heartbeat_thread.is_alive():
            return
        self._stop.clear()

        def _loop() -> None:
            while not self._stop.is_set():
                interval = (self.heartbeat_interval
                            if self.heartbeat_interval is not None
                            else float(getattr(task_service, "HEARTBEAT_S", 15.0)))
                if self._stop.wait(max(0.01, float(interval))):
                    break
                try:
                    self.heartbeat_once()
                except Exception as e:
                    self.last_heartbeat_error = f"{type(e).__name__}: {e}"

        self._heartbeat_thread = threading.Thread(
            target=_loop, daemon=True, name="lithub-task-heartbeat")
        self._heartbeat_thread.start()

    def heartbeat_once(self) -> dict:
        """One heartbeat tick: renew leases, detect lost tasks, force due cancels."""
        db = self.db
        if db is None or getattr(db, "read_only", False):
            return {"renewed": [], "lost": [], "forced": []}
        with self._lock:
            active = set(self._active_ids)
        lost: list[int] = []
        try:
            renewed = task_service.heartbeat_worker(db, self.boot_id)
        except Exception as e:
            self.last_heartbeat_error = f"{type(e).__name__}: {e}"
            for tid in active:
                with self._lock:
                    self._lost.add(tid)
                self.wake(tid)
                lost.append(tid)
            return {"renewed": [], "lost": sorted(lost), "forced": [],
                    "error": self.last_heartbeat_error}
        renewed_set = set(renewed)
        for tid in list(active):
            if tid not in renewed_set:
                # verify task still exists/active for this worker before declaring lost
                try:
                    st = task_service.checkpoint_status(db, tid, worker_id=self.boot_id)
                except Exception:
                    st = {"stop": True, "reason": "missing"}
                if st.get("reason") in ("lost", "missing", "terminal"):
                    task = st.get("task") or {}
                    if task.get("status") == "queued":
                        # Spawned locally but its worker has not called
                        # start_task yet (worker_id is still NULL).  A queued
                        # task has no lease to lose; marking it lost here would
                        # make the worker's later checkpoints stop forever.
                        continue
                    if task.get("status") not in task_service.ACTIVE_STATUSES:
                        continue
                    with self._lock:
                        self._lost.add(tid)
                    self.wake(tid)
                    lost.append(tid)
        forced: list[dict] = []
        try:
            forced = task_service.force_cancel_due(db, self.root)
            for f in forced:
                self.wake(int(f["task_id"]))
        except Exception as e:
            self.last_heartbeat_error = f"{type(e).__name__}: {e}"
        return {"renewed": renewed, "lost": lost, "forced": forced}

    def recover(self) -> list[dict]:
        """Recover stale tasks (expired lease + confirmed dead worker)."""
        db = self.db
        if db is None or getattr(db, "read_only", False):
            return []
        with self._lock:
            local = set(self._active_ids)
        res = task_service.recover_stale_tasks(
            db, self.root, current_boot_id=self.boot_id,
            active_task_ids=local, is_worker_alive=self._is_worker_alive)
        for item in res:
            self.wake(int(item["task_id"]))
        return res

    def _is_worker_alive(self, task: dict) -> bool:
        tid = int(task.get("id") or 0)
        worker = str(task.get("worker_id") or "")
        with self._lock:
            if tid in self._active_ids and worker == self.boot_id:
                return True
            for th in self._threads.get(tid, []):
                if th.is_alive():
                    return True
        # A worker whose boot id still holds the OS write lock is alive, even
        # when this manager has no local thread handle for it (e.g. manual
        # start_task in the same process).
        try:
            from .core.lock import probe_lock
            probe = probe_lock(self.root)
            if probe.get("held") and isinstance(probe.get("holder"), dict):
                if probe["holder"].get("boot_id") == worker:
                    return True
        except Exception:
            # Cannot determine lock ownership: treat the worker as possibly
            # alive so recovery never preempts on an inconclusive probe.
            return True
        if worker == self.boot_id:
            return False
        return False

    def close(self, wait_timeout: float = 5.0) -> None:
        """Stop local workers/heartbeat BEFORE the database is closed."""
        if self.closed:
            return
        self.closed = True
        try:
            if not self.read_only:
                self.cancel_all()
        except Exception:
            pass
        try:
            self.wait_all(wait_timeout)
        except Exception:
            pass
        self._stop.set()
        th = self._heartbeat_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(0.5, min(wait_timeout, 2.0)))
        self._heartbeat_thread = None
        with self._lock:
            self._events.clear()
            self._threads.clear()
            self._active_ids.clear()
            self._lost.clear()

    # ------------------------------------------------------ task operations
    def create_task(self, **kwargs) -> tuple[dict, bool]:
        return task_service.create_task(self.db, **kwargs)

    def get_task(self, task_id: int, **kwargs) -> dict:
        return task_service.get_task(self.db, task_id, **kwargs)

    def list_tasks(self, **kwargs) -> list[dict]:
        return task_service.list_tasks(self.db, **kwargs)

    # concise aliases (the old placeholder exposed these names)
    def list(self, **kwargs) -> list[dict]:
        return self.list_tasks(**kwargs)

    def show(self, task_id: int, **kwargs) -> dict:
        return self.get_task(int(task_id), **kwargs)

    def events(self, task_id: int, **kwargs) -> list[dict]:
        return task_service.list_events(self.db, int(task_id), **kwargs)

    def request_cancel(self, task_id: int) -> dict:
        res = task_service.request_cancel(self.db, task_id)
        self.wake(int(task_id))
        return res

    cancel = request_cancel

    def cancel_all(self) -> list[dict]:
        db = self.db
        if db is None or getattr(db, "read_only", False):
            return []
        out = []
        try:
            active = task_service.list_active_tasks(db)
        except Exception:
            return []
        for t in active:
            try:
                r = task_service.request_cancel(db, int(t["id"]))
                self.wake(int(t["id"]))
                out.append({"task_id": int(t["id"]), "result": r})
            except Exception:
                pass
        return out

    def should_stop(self, task_id: int) -> bool:
        tid = int(task_id)
        with self._lock:
            if tid in self._lost:
                return True
        db = self.db
        if db is None:
            return True
        try:
            st = task_service.checkpoint_status(db, tid, worker_id=self.boot_id)
        except Exception:
            return True
        if st.get("reason") == "lost":
            with self._lock:
                self._lost.add(tid)
        return bool(st.get("stop"))

    def checkpoint(self, task_id: int) -> dict:
        """Checkpoint used by long running workers."""
        tid = int(task_id)
        with self._lock:
            if tid in self._lost:
                return {"stop": True, "reason": "lost", "task": None}
        db = self.db
        if db is None:
            return {"stop": True, "reason": "missing", "task": None}
        st = task_service.checkpoint_status(db, tid, worker_id=self.boot_id)
        if st.get("reason") == "lost":
            with self._lock:
                self._lost.add(tid)
        return st

    def check_cancelled(self, task_id: int) -> bool:
        return self.should_stop(task_id)

    # ------------------------------------------------------------ runtime
    def register_thread(self, task_id: int, thread: threading.Thread) -> threading.Thread:
        tid = int(task_id)
        with self._lock:
            self._threads.setdefault(tid, []).append(thread)
            self._active_ids.add(tid)
        return thread

    def spawn(self, task_id: int, target: Callable, args: tuple = (),
              kwargs: dict | None = None, name: str | None = None) -> threading.Thread:
        tid = int(task_id)
        kwargs = kwargs or {}

        def _runner():
            try:
                target(*args, **kwargs)
            finally:
                with self._lock:
                    threads = self._threads.get(tid) or []
                    live = [t for t in threads if t.is_alive()
                            and t is not threading.current_thread()]
                    if live:
                        self._threads[tid] = live
                    else:
                        self._threads.pop(tid, None)
                        self._active_ids.discard(tid)
                        self._lost.discard(tid)

        th = threading.Thread(target=_runner, daemon=True,
                              name=name or f"lithub-task-{tid}")
        self.register_thread(tid, th)
        th.start()
        return th

    def recover_lost(self, task_id: int) -> bool:
        """Allow a worker handle to attach back to a recovered task (tests)."""
        with self._lock:
            return self._lost.discard(int(task_id)) or True

    def local_active_task_ids(self) -> list[int]:
        with self._lock:
            return sorted(self._active_ids)

    def wake(self, task_id: int) -> None:
        with self._lock:
            ev = self._events.setdefault(int(task_id), threading.Event())
        ev.set()

    def wait_event(self, task_id: int, timeout: float = 2.0) -> bool:
        with self._lock:
            ev = self._events.setdefault(int(task_id), threading.Event())
        signalled = ev.wait(max(0.01, float(timeout)))
        ev.clear()
        return signalled

    def wait_task(self, task_id: int, timeout: float = 30.0) -> bool:
        tid = int(task_id)
        import time as _t
        deadline = _t.time() + max(0.0, float(timeout))
        while True:
            with self._lock:
                threads = list(self._threads.get(tid, []))
            alive = [t for t in threads if t.is_alive()]
            if not alive:
                return True
            remain = deadline - _t.time()
            if remain <= 0:
                return False
            alive[0].join(min(0.2, remain))

    def wait_all(self, timeout: float = 30.0) -> list[int]:
        """Join all local worker threads; returns ids still alive afterwards."""
        import time as _t
        deadline = _t.time() + max(0.0, float(timeout))
        while True:
            with self._lock:
                pairs = [(tid, th) for tid, ths in self._threads.items()
                         for th in ths]
            alive = [(tid, th) for tid, th in pairs if th.is_alive()]
            if not alive:
                return []
            if _t.time() >= deadline:
                return sorted({tid for tid, _ in alive})
            for _tid, th in alive:
                remain = deadline - _t.time()
                if remain <= 0:
                    break
                th.join(min(0.1, remain))


# -------------------------------------------------------------- standalone

def resolve_manager(*, cfg=None, db=None, root: Path | str | None = None) -> TaskManager:
    """Return the active AppContext's manager when it owns *db*, else standalone."""
    try:
        from .core.bootstrap import current_context
        ctx = current_context()
    except Exception:
        ctx = None
    if ctx is not None and not getattr(ctx, "closed", False):
        mgr = getattr(ctx, "task_manager", None)
        if mgr is not None and getattr(mgr, "available", False):
            if db is None or mgr.db is db:
                return mgr
    return TaskManager(cfg=cfg, db=db, root=(root if root is not None else
                                            getattr(cfg, "root", None)),
                       boot_id=f"standalone-{threading.get_ident()}")


__all__ = ["TaskManager", "resolve_manager"]
