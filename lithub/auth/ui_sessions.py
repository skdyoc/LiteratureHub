"""In-memory desktop UI session registry (2.0-b2).

``human`` mode tool confirmation requires ``local-ui``: a ``desktop_owner``
Bearer token **plus** a live UI session token issued by the running service
to the app window.  Sessions live only in this process (never on disk), are
bound to the owner client id and the current ``boot_id``, expire after a TTL,
and vanish when the service restarts / closes.

Only the SHA-256 hash of a session token is stored in memory; the plaintext
token is returned once by ``POST /api/v1/auth/ui-sessions`` and is sent by
the app in the ``X-LitHub-UI-Session`` header only to the local base origin.
"""
from __future__ import annotations

import hashlib
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

TOKEN_PREFIX = "lh_ui_"
SESSION_PREFIX = "uis_"
DEFAULT_TTL_S = 8 * 3600
MAX_SESSIONS = 16


def _now_ts() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class UiSessionRegistry:
    """Process-local registry created per AppContext (one per boot id)."""

    def __init__(self, boot_id: str, *, ttl_s: int = DEFAULT_TTL_S,
                 max_sessions: int = MAX_SESSIONS, clock=_now_ts):
        self.boot_id = str(boot_id)
        self.ttl_s = int(ttl_s)
        self.max_sessions = int(max_sessions)
        self._clock = clock
        self._lock = threading.RLock()
        self._by_hash: dict[str, dict[str, Any]] = {}

    def _prune(self) -> None:
        now = self._clock()
        dead = [h for h, r in self._by_hash.items() if r["expires_ts"] <= now]
        for h in dead:
            self._by_hash.pop(h, None)
        if len(self._by_hash) > self.max_sessions:
            ordered = sorted(self._by_hash.items(),
                             key=lambda kv: kv[1]["created_ts"])
            for h, _ in ordered[:len(self._by_hash) - self.max_sessions]:
                self._by_hash.pop(h, None)

    def issue(self, client_id: str, credential_type: str = "desktop_owner",
              *, ttl_s: int | None = None) -> dict:
        if credential_type != "desktop_owner":
            raise PermissionError("UI sessions can only be issued to desktop_owner")
        ttl = int(ttl_s if ttl_s is not None else self.ttl_s)
        now = self._clock()
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        session_id = SESSION_PREFIX + secrets.token_hex(8)
        record = {
            "session_id": session_id,
            "token_hash": _hash(token),
            "client_id": str(client_id),
            "credential_type": "desktop_owner",
            "boot_id": self.boot_id,
            "created_ts": now,
            "expires_ts": now + ttl,
            "created_at": _iso(now),
            "expires_at": _iso(now + ttl),
        }
        with self._lock:
            self._prune()
            self._by_hash[record["token_hash"]] = record
        return {"session_id": session_id, "token": token,
                "expires_at": record["expires_at"],
                "boot_id": self.boot_id}

    def verify(self, token: str | None, *, client_id: str | None = None,
               credential_type: str | None = None,
               boot_id: str | None = None) -> dict:
        if not token or not isinstance(token, str) or not token.strip():
            return {"ok": False, "reason": "missing"}
        token = token.strip()
        with self._lock:
            rec = self._by_hash.get(_hash(token))
            if rec is None:
                return {"ok": False, "reason": "invalid"}
            now = self._clock()
            if rec["expires_ts"] <= now:
                self._by_hash.pop(rec["token_hash"], None)
                return {"ok": False, "reason": "expired"}
        if boot_id is not None and rec["boot_id"] != str(boot_id):
            return {"ok": False, "reason": "boot_mismatch"}
        if client_id is not None and rec["client_id"] != str(client_id):
            return {"ok": False, "reason": "client_mismatch"}
        if credential_type is not None and rec["credential_type"] != credential_type:
            return {"ok": False, "reason": "credential_mismatch"}
        return {"ok": True, "reason": "",
                "session_id": rec["session_id"],
                "client_id": rec["client_id"],
                "credential_type": rec["credential_type"],
                "boot_id": rec["boot_id"],
                "expires_at": rec["expires_at"]}

    def count(self) -> int:
        with self._lock:
            self._prune()
            return len(self._by_hash)

    def clear(self) -> None:
        with self._lock:
            self._by_hash.clear()
