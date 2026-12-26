"""API client rows (``api_clients`` table) and bearer-token operations.

Rules:
- only ``token_hash`` (SHA-256 hex) is stored; the plaintext token is shown
  once at creation/rotation and never returned by list/authenticate;
- ``credential_type`` is a server-side column (desktop_owner / cli_owner /
  external_client) - never read from a request body or header;
- owner rows are managed by auth.owner (DPAPI credential file) and cannot be
  revoked/rotated through the generic client endpoints.
"""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from typing import Any

from . import scopes as scopes_mod

TOKEN_PREFIX = "lh_"
CLIENT_COLUMNS = ("client_id", "name", "token_hash", "scopes",
                  "credential_type", "created_at", "last_used_at",
                  "revoked_at")


class ClientError(ValueError):
    """Validation/business error for client management (-> 422/409)."""

    def __init__(self, message: str, *, status_code: int = 422,
                 code: str = "client_error"):
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_client_id(credential_type: str = "external_client") -> str:
    prefix = {
        "desktop_owner": "owner_desktop_",
        "cli_owner": "owner_cli_",
    }.get(credential_type, "client_")
    return prefix + secrets.token_hex(8)


def _parse_scopes(raw: Any) -> list[str]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    return list(raw) if isinstance(raw, list) else []


def _public_row(row: Any) -> dict:
    d = dict(row)
    d["scopes"] = _parse_scopes(d.get("scopes"))
    d.pop("token_hash", None)
    return d


def _row_to_dict(row: Any) -> dict | None:
    if row is None:
        return None
    return dict(row)


def ensure_table(db) -> None:
    """Raise a clear error when the schema predates api_clients."""
    try:
        db._conn.execute("SELECT 1 FROM api_clients LIMIT 1").fetchone()
    except Exception as e:
        msg = str(e).lower()
        if "no such table" in msg:
            raise ClientError(
                "api_clients table is missing in this database; run the "
                "explicit schema migration first (lithub migrate --check)",
                status_code=409, code="SCHEMA_MIGRATION_REQUIRED") from e
        raise


def _insert(db, *, client_id: str, name: str, token_hash_hex: str,
            scopes: list[str], credential_type: str, created_at: str | None = None) -> dict:
    ensure_table(db)
    ts = created_at or _now()
    with db.tx() as c:
        c.execute(
            "INSERT INTO api_clients(client_id, name, token_hash, scopes, "
            "credential_type, created_at, last_used_at, revoked_at) "
            "VALUES(?,?,?,?,?,?,NULL,NULL)",
            (client_id, name, token_hash_hex,
             json.dumps(scopes, ensure_ascii=False), credential_type, ts))
    return {"client_id": client_id, "name": name, "scopes": list(scopes),
            "credential_type": credential_type, "created_at": ts,
            "last_used_at": None, "revoked_at": None}


def create_owner_client(db, credential_type: str, *, name: str | None = None,
                        created_at: str | None = None) -> dict:
    """Internal: create an owner row with fresh token; returns token once."""
    if credential_type not in scopes_mod.OWNER_TYPES:
        raise ClientError(f"not an owner credential type: {credential_type}")
    token = new_token()
    cid = new_client_id(credential_type)
    label = name or ("桌面 app 所有者凭据" if credential_type == "desktop_owner"
                     else "CLI 所有者凭据")
    row = _insert(db, client_id=cid, name=label,
                  token_hash_hex=token_hash(token),
                  scopes=list(scopes_mod.OWNER_SCOPES),
                  credential_type=credential_type, created_at=created_at)
    return {**row, "token": token}


def list_owner_rows(db, *, active_only: bool = True) -> list[dict]:
    ensure_table(db)
    try:
        rows = db._conn.execute(
            "SELECT * FROM api_clients WHERE credential_type IN "
            "('desktop_owner','cli_owner')"
            + (" AND revoked_at IS NULL" if active_only else "")
            + " ORDER BY created_at, client_id").fetchall()
    except Exception as e:
        if "no such table" in str(e).lower():
            raise ClientError(
                "api_clients table is missing in this database; run "
                "`lithub migrate --apply` (after manual confirmation)",
                status_code=409, code="SCHEMA_MIGRATION_REQUIRED") from e
        raise
    return [dict(r) for r in rows]


def find_by_client_id(db, client_id: str) -> dict | None:
    row = db._conn.execute(
        "SELECT * FROM api_clients WHERE client_id=?", (client_id,)).fetchone()
    return _row_to_dict(row)


def authenticate(db, token: str) -> dict | None:
    """Look up a live client by bearer token.  -> principal dict or None."""
    if not isinstance(token, str) or not token.strip():
        return None
    token = token.strip()
    try:
        row = db._conn.execute(
            "SELECT client_id, name, scopes, credential_type, last_used_at "
            "FROM api_clients WHERE token_hash=? AND revoked_at IS NULL",
            (token_hash(token),)).fetchone()
    except Exception:
        return None
    if not row:
        return None
    scopes = _parse_scopes(row["scopes"])
    return {"client_id": row["client_id"], "name": row["name"],
            "scopes": scopes,
            "credential_type": row["credential_type"],
            "last_used_at": row["last_used_at"]}


def touch_last_used(db, client_id: str, *, min_interval_s: float = 60.0) -> None:
    """Best-effort last_used_at update; never lets bookkeeping fail a request."""
    try:
        row = db._conn.execute(
            "SELECT last_used_at FROM api_clients WHERE client_id=?",
            (client_id,)).fetchone()
        if row and row["last_used_at"]:
            try:
                prev = datetime.fromisoformat(row["last_used_at"])
                now_dt = datetime.now(timezone.utc)
                if prev.tzinfo is None:
                    prev = prev.replace(tzinfo=timezone.utc)
                if (now_dt - prev).total_seconds() < min_interval_s:
                    return
            except ValueError:
                pass
        with db.tx() as c:
            c.execute("UPDATE api_clients SET last_used_at=? WHERE client_id=?",
                      (_now(), client_id))
    except Exception:
        pass


# ---------------------------------------------------------------- management

def list_clients(db, *, include_revoked: bool = True) -> list[dict]:
    ensure_table(db)
    rows = db._conn.execute(
        "SELECT * FROM api_clients ORDER BY created_at, client_id").fetchall()
    out = []
    for r in rows:
        if not include_revoked and r["revoked_at"]:
            continue
        out.append(_public_row(r))
    return out


def create_client(db, *, name: str, scopes: Any = None,
                  credential_type: str = "external_client") -> dict:
    ensure_table(db)
    name = (name or "").strip() if isinstance(name, str) else ""
    if not name or len(name) > 120:
        raise ClientError("name must be 1..120 characters")
    if credential_type != "external_client":
        raise ClientError("only external_client tokens can be created here; "
                          "owner credentials are managed by auth.owner")
    try:
        sc = scopes_mod.normalize_scopes(scopes, default=(scopes_mod.READ,))
    except ValueError as e:
        raise ClientError(str(e)) from e
    if not sc:
        raise ClientError("at least one scope is required")
    token = new_token()
    cid = new_client_id(credential_type)
    row = _insert(db, client_id=cid, name=name, token_hash_hex=token_hash(token),
                  scopes=sc, credential_type=credential_type)
    return {**row, "token": token}


def revoke_client(db, client_id: str) -> dict:
    ensure_table(db)
    row = find_by_client_id(db, client_id)
    if not row:
        raise KeyError(client_id)
    if row["credential_type"] != "external_client":
        raise ClientError(
            "owner credentials cannot be revoked here; use `lithub client "
            "recover-owner` with the service stopped", status_code=409,
            code="owner_credential")
    if row["revoked_at"]:
        return _public_row(row)
    ts = _now()
    with db.tx() as c:
        c.execute("UPDATE api_clients SET revoked_at=? WHERE client_id=? "
                  "AND revoked_at IS NULL", (ts, client_id))
    return _public_row(find_by_client_id(db, client_id))


def rotate_client(db, client_id: str) -> dict:
    ensure_table(db)
    row = find_by_client_id(db, client_id)
    if not row:
        raise KeyError(client_id)
    if row["credential_type"] != "external_client":
        raise ClientError(
            "owner credentials cannot be rotated here; use `lithub client "
            "recover-owner` with the service stopped", status_code=409,
            code="owner_credential")
    if row["revoked_at"]:
        raise ClientError("cannot rotate a revoked client", status_code=409,
                          code="client_revoked")
    token = new_token()
    with db.tx() as c:
        c.execute("UPDATE api_clients SET token_hash=? WHERE client_id=?",
                  (token_hash(token), client_id))
    fresh = _public_row(find_by_client_id(db, client_id))
    return {**fresh, "token": token}
