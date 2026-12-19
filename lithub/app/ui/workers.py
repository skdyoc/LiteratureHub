"""线程纪律的落地:接口调用在工作线程,界面只在主线程改。

- ``ui_call(fn)``  工作线程里用:把 ``fn`` 交给主线程执行并等它的返回值(对应页面里的
                  ``await`` 一个弹窗 / 确认框);已经在主线程时就直接调用;
- ``ui_post(fn)``  不等结果的版本(刷新进度条之类);
- ``Tasks``        登记在跑的任务(关窗口时据此问一句),把没接住的异常交给界面。

主线程永远不等工作线程(``Tasks`` 不提供 join):工作线程等主线程是允许的,反过来会死锁。
"""
from __future__ import annotations

import queue
import threading
import traceback
from typing import Any, Callable

from PySide6 import QtCore, QtWidgets


class ShuttingDown(Exception):
    """The window is closing: a worker stops what it was doing without complaining."""


#: the thread that imports this module is the one the widgets live on
_GUI_THREAD = threading.get_ident()


def in_gui() -> bool:
    """Is this the thread that owns the widgets? (This module is imported on it.)"""
    return threading.get_ident() == _GUI_THREAD


class _Bridge(QtCore.QObject):
    """Lives in the main thread; its signal is the door every worker knocks on."""
    _call = QtCore.Signal(object)
    closed = False

    @QtCore.Slot(object)
    def _run(self, fn) -> None:
        try:
            fn()
        except RuntimeError:
            pass            # the C++ widget a callback pointed at is already gone


_BRIDGE = _Bridge()
_BRIDGE._call.connect(_BRIDGE._run, QtCore.Qt.ConnectionType.QueuedConnection)


def close_bridge() -> None:
    """The window is going away: from here on every ui_post / ui_call from a worker
    raises ShuttingDown instead of touching widgets that may already be gone."""
    _BRIDGE.closed = True


def reopen_bridge() -> None:
    """A new main window brings its own workers: the door is open again. (A process
    hosts one main window at a time; the test suite builds them one after another.)"""
    _BRIDGE.closed = False


def ui_post(fn: Callable, *args, **kwargs) -> None:
    """Run fn on the GUI thread, don't wait for it."""
    if _BRIDGE.closed:
        raise ShuttingDown()
    _BRIDGE._call.emit(lambda: fn(*args, **kwargs))


def ui_call(fn: Callable, *args, **kwargs) -> Any:
    """Run fn on the GUI thread and wait for its result (a dialog's answer, a value
    read off a widget). Only ever called from a worker thread while the GUI thread
    keeps pumping events - never with the GUI thread blocked on that worker."""
    if in_gui():
        return fn(*args, **kwargs)
    box: queue.Queue = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            box.put((True, fn(*args, **kwargs)))
        except BaseException as e:        # the answer is handed back, not raised here
            box.put((False, e))

    ui_post(run)
    ok, value = box.get()
    if ok:
        return value
    raise value


class Tasks:
    """The background work this window started, by name (what the close prompt lists)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live: dict[threading.Thread, str] = {}

    def running(self) -> list[str]:
        with self._lock:
            return list(self._live.values())

    def start(self, name: str, fn: Callable, *args,
              done: Callable | None = None, fail: Callable | None = None) -> threading.Thread:
        holder: dict[str, threading.Thread] = {}

        def runner() -> None:
            try:
                try:
                    out = fn(*args)
                except ShuttingDown:
                    return
                except Exception as e:       # reported on the GUI thread, never lost in a thread
                    traceback.print_exc()
                    if fail is not None:
                        try:
                            ui_post(fail, e)
                        except ShuttingDown:
                            pass
                    return
                if done is not None:
                    try:
                        ui_post(done, out)
                    except ShuttingDown:
                        pass
            finally:             # finished only AFTER its last message is in the queue: what the
                with self._lock:  # done() callback starts counts as running, with no gap between
                    self._live.pop(holder.get("thread"), None)

        thread = threading.Thread(target=runner, daemon=True, name=name)
        holder["thread"] = thread
        with self._lock:
            self._live[thread] = name
        thread.start()
        return thread
