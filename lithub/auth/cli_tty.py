"""CLI real-TTY confirmation proof registry (2.0-b2).

``human`` mode tool confirmation accepts ``cli-tty``: a ``cli_owner`` Bearer
token **plus** a short-lived one-time proof issued after the CLI verified it
runs on a real terminal and a human typed the exact ``confirm <challenge>``
response.  The server side of the challenge lives only in process memory,
bound to the cli_owner client id, the current ``boot_id`` and the specific
tool request id; the plaintext proof token (``lh_cli_…``) is shown once and
only its SHA-256 hash is kept here.

Honest boundary: the server cannot directly observe the CLI's stdin/stdout;
the CLI enforces ``isatty()`` locally before beginning the challenge.  Like
all owner credentials, this protects against non-interactive external tokens
and accidental automation - not against the same OS user who can already
decrypt the DPAPI owner credential.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Any

PROOF_TOKEN_PREFIX = "lh_cli_"
PROOF_ID_PREFIX = "ctp_"
DEFAULT_TTL_S = 120
MAX_ATTEMPTS = 3


def _now_ts() -> float:
    return time.time()


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class CliTtyRegistry:
    def __init__(self, boot_id: str, *, ttl_s: int = DEFAULT_TTL_S,
                 clock=_now_ts):
        self.boot_id = str(boot_id)
        self.ttl_s = int(ttl_s)
        self._clock = clock
        self._lock = threading.RLock()
        self._challenges: dict[str, dict[str, Any]] = {}
        self._proofs: dict[str, dict[str, Any]] = {}

    def _prune(self) -> None:
        now = self._clock()
        for store in (self._challenges, self._proofs):
            dead = [k for k, r in store.items() if r["expires_ts"] <= now]
            for k in dead:
                store.pop(k, None)

    def begin(self, client_id: str, *, request_id: str | None = None,
              ttl_s: int | None = None) -> dict:
        ttl = int(ttl_s if ttl_s is not None else self.ttl_s)
        now = self._clock()
        proof_id = PROOF_ID_PREFIX + secrets.token_hex(8)
        # human-readable challenge: 4 groups of 4 hex chars, still high entropy
        raw = secrets.token_hex(8).upper()
        challenge = "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))
        rec = {
            "proof_id": proof_id,
            "client_id": str(client_id),
            "request_id": str(request_id) if request_id else None,
            "challenge_hash": _hash(challenge),
            "attempts": 0,
            "created_at": _iso(now),
            "expires_ts": now + ttl,
            "expires_at": _iso(now + ttl),
            "consumed": False,
        }
        with self._lock:
            self._prune()
            self._challenges[proof_id] = rec
        return {"proof_id": proof_id, "challenge": challenge,
                "expires_at": rec["expires_at"], "boot_id": self.boot_id}

    def complete(self, proof_id: str, response: str, *,
                 client_id: str, request_id: str | None = None,
                 ttl_s: int | None = None) -> dict:
        now = self._clock()
        with self._lock:
            self._prune()
            rec = self._challenges.get(str(proof_id or ""))
            if rec is None:
                return {"ok": False, "reason": "invalid_proof_id"}
            if rec["client_id"] != str(client_id):
                return {"ok": False, "reason": "client_mismatch"}
            if int(rec["attempts"]) >= MAX_ATTEMPTS:
                self._challenges.pop(rec["proof_id"], None)
                return {"ok": False, "reason": "too_many_attempts"}
            rec["attempts"] = int(rec["attempts"]) + 1
            if rec["expires_ts"] <= now:
                self._challenges.pop(rec["proof_id"], None)
                return {"ok": False, "reason": "expired"}
            if request_id is not None and rec.get("request_id") not in (
                    None, str(request_id)):
                return {"ok": False, "reason": "request_mismatch"}
            resp_text = (response or "").strip()
            if resp_text.lower().startswith("confirm "):
                resp_text = resp_text[len("confirm "):].strip()
            given = _hash(resp_text)
            if not hmac.compare_digest(given, rec["challenge_hash"]):
                return {"ok": False, "reason": "challenge_mismatch"}
            if rec["consumed"]:
                return {"ok": False, "reason": "already_used"}
            rec["consumed"] = True
            ttl = int(ttl_s if ttl_s is not None else self.ttl_s)
            token = PROOF_TOKEN_PREFIX + secrets.token_urlsafe(32)
            proof = {
                "proof_id": rec["proof_id"],
                "token_hash": _hash(token),
                "client_id": rec["client_id"],
                "request_id": str(request_id) if request_id is not None
                else rec.get("request_id"),
                "boot_id": self.boot_id,
                "created_ts": now,
                "expires_ts": now + ttl,
                "expires_at": _iso(now + ttl),
                "consumed": False,
            }
            self._proofs[proof["token_hash"]] = proof
            self._challenges.pop(rec["proof_id"], None)
        return {"ok": True, "proof_id": rec["proof_id"], "token": token,
                "expires_at": proof["expires_at"], "boot_id": self.boot_id}

    def verify(self, token: str | None, *, client_id: str,
               request_id: str | None = None,
               boot_id: str | None = None) -> dict:
        if not token or not isinstance(token, str) or not token.strip():
            return {"ok": False, "reason": "missing"}
        token = token.strip()
        with self._lock:
            rec = self._proofs.get(_hash(token))
            if rec is None:
                return {"ok": False, "reason": "invalid"}
            if rec["expires_ts"] <= self._clock():
                self._proofs.pop(rec["token_hash"], None)
                return {"ok": False, "reason": "expired"}
            if rec["client_id"] != str(client_id):
                return {"ok": False, "reason": "client_mismatch"}
            if boot_id is not None and rec["boot_id"] != str(boot_id):
                return {"ok": False, "reason": "boot_mismatch"}
            if request_id is not None and rec.get("request_id") not in (
                    None, str(request_id)):
                return {"ok": False, "reason": "request_mismatch"}
            if rec.get("consumed"):
                return {"ok": False, "reason": "already_used"}
            return {"ok": True, "reason": "", "proof_id": rec["proof_id"],
                    "expires_at": rec["expires_at"]}

    def consume(self, token: str) -> bool:
        with self._lock:
            rec = self._proofs.pop(_hash(token.strip()), None)
            if rec is None:
                return False
            rec["consumed"] = True
            return True

    def clear(self) -> None:
        with self._lock:
            self._challenges.clear()
            self._proofs.clear()
