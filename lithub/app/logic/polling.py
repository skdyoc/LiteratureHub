"""批次进度轮询:``/api/batch-progress/{id}``,2 秒一次(与页面相同)。

在工作线程里阻塞地转,每拿到一次就调 ``on_update``(界面层在里面把更新转到主线程)。
"""
from __future__ import annotations

import time
from typing import Callable

from .. import paths
from ..api import ApiError


def poll_batch(api, batch_id: int, on_update: Callable[[dict], None] | None = None,
               interval: float = 2.0, sleep=time.sleep) -> dict | None:
    """Poll until the batch reports ``done``. -> the final payload.

    ``None`` when the batch state is gone (404: the service was restarted) - the
    caller cannot wait for a result that nobody keeps any more. Every other
    error is transient: the next round asks again, exactly like the page."""
    while True:
        try:
            p = api.get(paths.BATCH_PROGRESS.format(batch_id))
        except ApiError as e:
            if e.status == 404:
                return None
        else:
            if on_update is not None:
                on_update(p)
            if p.get("state") == "done":
                return p
        sleep(interval)


def poll_until(api, path: str, is_final: Callable[[dict], bool],
               on_update: Callable[[dict], None] | None = None,
               interval: float = 2.0, sleep=time.sleep,
               params: dict | None = None) -> dict:
    """The same loop for an endpoint that only stops on a final state
    (CDP: ``done`` / ``error``). A failed poll is skipped - never posted
    "unknown" on purpose, never allowed to end the wait."""
    while True:
        try:
            p = api.get(path, **(params or {}))
        except ApiError:
            p = None
        if p is not None:
            if on_update is not None:
                on_update(p)
            if is_final(p):
                return p
        sleep(interval)
