"""Owner credentials protected with Windows DPAPI.

The owner credential file lives under the data root::

    <root>/secrets/owner_credential.dpapi

It is a JSON envelope ``{"version":1,"protection":"dpapi",
"ciphertext":"<base64>"}`` whose plaintext is the JSON mapping::

    {"version":1, "clients": {"desktop_owner": {"client_id":..., "token":...},
                              "cli_owner": {"client_id":..., "token":...}}}

Plaintext tokens never touch the database (only SHA-256 ``token_hash`` is
stored in ``api_clients``) and never appear in logs or error messages.

Startup rule (2.0-b1): when the database already has owner rows but the
credential file is missing, corrupt, mismatched or DPAPI is unavailable,
startup MUST NOT silently rebuild it.  :func:`ensure_owner_credentials`
returns an error status (bootstrap raises) and doctor reports it; the only
recovery is the explicit offline :func:`recover_owner` (service stopped, no
write lock, real TTY, explicit confirmation).
"""
from __future__ import annotations

import base64
import json
import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import clients as clients_mod
from . import dpapi
from . import scopes as scopes_mod

OWNER_FILE_NAME = "owner_credential.dpapi"
ENVELOPE_VERSION = 1
PROTECTION = "dpapi"
OWNER_ROLES = ("desktop_owner", "cli_owner")
RECOVER_CONFIRM_WORD = "recover-owner"


class OwnerCredentialError(RuntimeError):
    def __init__(self, message: str, *, status: str = "error",
                 code: str = "OWNER_CREDENTIAL_ERROR"):
        super().__init__(message)
        self.status = status
        self.code = code


@dataclass
class OwnerCredential:
    """Loaded owner credentials.  Tokens are intentionally not in repr()."""

    clients: dict[str, dict] = field(repr=False)
    source: str = "dpapi"

    def token(self, credential_type: str) -> str:
        return str(self.clients[credential_type]["token"])

    def client_id(self, credential_type: str) -> str:
        return str(self.clients[credential_type]["client_id"])

    def __repr__(self) -> str:  # never expose tokens through repr/logs
        return (f"OwnerCredential(clients="
                f"{sorted(self.clients.keys())}, source={self.source!r})")


class _CredentialFileError(OwnerCredentialError):
    def __init__(self, message: str, *, status: str):
        super().__init__(message, status=status,
                         code="OWNER_CREDENTIAL_" + status.upper())


def credential_path(root: Path | str) -> Path:
    from ..core.libraries import profile
    return profile(root) / "secrets" / OWNER_FILE_NAME


def _root_of(root_or_cfg) -> Path:
    if isinstance(root_or_cfg, (str, bytes, __import__("os").PathLike)):
        return Path(root_or_cfg)
    root = getattr(root_or_cfg, "root", None)
    return Path(root) if root is not None else Path(root_or_cfg)


def _now() -> str:
    return clients_mod._now()


def _validate_inner(obj: Any) -> dict[str, dict]:
    if not isinstance(obj, dict):
        raise _CredentialFileError("credential plaintext is not a JSON object",
                                   status="corrupt")
    if obj.get("version") != 1:
        raise _CredentialFileError("credential plaintext has unknown version",
                                   status="corrupt")
    clients = obj.get("clients")
    if not isinstance(clients, dict):
        raise _CredentialFileError("credential plaintext has no clients map",
                                   status="corrupt")
    out: dict[str, dict] = {}
    for role in OWNER_ROLES:
        item = clients.get(role)
        if not isinstance(item, dict):
            raise _CredentialFileError(
                f"credential plaintext misses role {role}", status="corrupt")
        cid, token = item.get("client_id"), item.get("token")
        if (not isinstance(cid, str) or not cid.strip()
                or not isinstance(token, str) or not token.startswith("lh_")
                or len(token) < 20):
            raise _CredentialFileError(
                f"credential role {role} has invalid client_id/token",
                status="corrupt")
        out[role] = {"client_id": cid, "token": token}
    return out


def _encrypt_clients(clients_map: dict[str, dict]) -> bytes:
    inner = {"version": 1, "clients": {r: {"client_id": clients_map[r]["client_id"],
                                          "token": clients_map[r]["token"]}
                                      for r in OWNER_ROLES}}
    plain = json.dumps(inner, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        cipher = dpapi.protect(plain)
    except dpapi.DpapiUnavailable as e:
        raise OwnerCredentialError(str(e), status="dpapi_unavailable",
                                   code="OWNER_DPAPI_UNAVAILABLE") from e
    except dpapi.DpapiError as e:
        raise OwnerCredentialError(f"DPAPI encrypt failed: {e}",
                                   status="dpapi_error",
                                   code="OWNER_DPAPI_ERROR") from e
    env = {"version": ENVELOPE_VERSION, "protection": PROTECTION,
           "ciphertext": base64.b64encode(cipher).decode("ascii")}
    return (json.dumps(env, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")) + "\n").encode("utf-8")


def _decrypt_file(path: Path) -> dict[str, dict]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        raise _CredentialFileError(f"cannot read credential file: {e}",
                                   status="corrupt") from e
    try:
        env = json.loads(raw)
    except ValueError as e:
        raise _CredentialFileError("credential file is not valid JSON",
                                   status="corrupt") from e
    if (not isinstance(env, dict) or env.get("version") != ENVELOPE_VERSION
            or env.get("protection") != PROTECTION
            or not isinstance(env.get("ciphertext"), str)):
        raise _CredentialFileError(
            "credential envelope has unknown version/protection", status="corrupt")
    try:
        cipher = base64.b64decode(env["ciphertext"], validate=True)
    except Exception as e:
        raise _CredentialFileError("credential ciphertext is not base64",
                                   status="corrupt") from e
    try:
        plain = dpapi.unprotect(cipher)
    except dpapi.DpapiUnavailable as e:
        raise OwnerCredentialError(str(e), status="dpapi_unavailable",
                                   code="OWNER_DPAPI_UNAVAILABLE") from e
    except dpapi.DpapiError as e:
        raise _CredentialFileError(f"DPAPI unprotect failed: {e}",
                                   status="corrupt") from e
    try:
        obj = json.loads(plain.decode("utf-8"))
    except Exception as e:
        raise _CredentialFileError("credential plaintext is corrupt",
                                   status="corrupt") from e
    return _validate_inner(obj)


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                    dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_name, 0o600)
        except OSError:
            pass
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def load_owner_credentials(root_or_cfg) -> OwnerCredential:
    """Load + decrypt the owner credential file (no DB access)."""
    root = _root_of(root_or_cfg)
    path = credential_path(root)
    if not path.is_file():
        raise _CredentialFileError(
            f"owner credential file is missing: {path}; run "
            "`lithub client recover-owner` with the service stopped",
            status="missing")
    try:
        clients_map = _decrypt_file(path)
    except OwnerCredentialError:
        raise
    return OwnerCredential(clients=clients_map, source=str(path))


def ensure_owner_credentials(cfg, db, *, root: Path | str | None = None
                             ) -> tuple[OwnerCredential | None, dict]:
    """Startup initialization / verification (never silently rebuilds).

    Returns ``(credential, status_dict)``.  An error status is returned (not
    raised) for missing/corrupt/mismatch cases; bootstrap converts it into a
    blocking BootstrapError.
    """
    root_p = Path(root) if root is not None else Path(cfg.root)
    path = credential_path(root_p)
    try:
        rows = clients_mod.list_owner_rows(db, active_only=True)
    except clients_mod.ClientError as e:
        return None, {"ok": False, "status": "schema_missing",
                      "message": str(e), "code": e.code}
    try:
        rows_all = clients_mod.list_owner_rows(db, active_only=False)
    except Exception as e:
        return None, {"ok": False, "status": "db_error",
                      "message": f"{type(e).__name__}: {e}"}

    if not path.is_file():
        if rows_all:
            return None, {
                "ok": False, "status": "missing_existing_owner",
                "message": ("数据库已有 owner 凭据记录，但凭据文件缺失: "
                            f"{path}；不会静默重建。请在服务停止且无写锁时运行 "
                            "`lithub client recover-owner`"),
                "path": str(path)}
        # first initialisation: encrypt BEFORE inserting rows, and compensate
        # rows/file on any failure so a DPAPI outage never leaves orphan owner
        # rows (which would require recover-owner) or a stale credential file.
        created_ids: list[str] = []
        file_written = False

        def _rollback_init() -> None:
            nonlocal file_written
            if file_written:
                try:
                    path.unlink()
                except OSError:
                    pass
                file_written = False
            if created_ids:
                try:
                    with db.tx() as c:
                        for cid in list(created_ids):
                            c.execute("DELETE FROM api_clients WHERE client_id=?",
                                      (cid,))
                except Exception:
                    pass
                created_ids.clear()

        try:
            clients_map = {
                role: {"client_id": clients_mod.new_client_id(role),
                       "token": clients_mod.new_token()}
                for role in OWNER_ROLES
            }
            data = _encrypt_clients(clients_map)
            ts = _now()
            with db.tx() as c:
                for role in OWNER_ROLES:
                    cid = clients_map[role]["client_id"]
                    label = ("桌面 app 所有者凭据" if role == "desktop_owner"
                             else "CLI 所有者凭据")
                    c.execute(
                        "INSERT INTO api_clients(client_id, name, token_hash, "
                        "scopes, credential_type, created_at, last_used_at, "
                        "revoked_at) VALUES(?,?,?,?,?,?,NULL,NULL)",
                        (cid, label,
                         clients_mod.token_hash(clients_map[role]["token"]),
                         json.dumps(list(scopes_mod.OWNER_SCOPES),
                                    ensure_ascii=False),
                         role, ts))
                    created_ids.append(cid)
            _atomic_write(path, data)
            file_written = True
            cred = OwnerCredential(clients=clients_map, source=str(path))
            return cred, {"ok": True, "status": "initialized",
                          "path": str(path),
                          "client_ids": {r: clients_map[r]["client_id"]
                                         for r in OWNER_ROLES}}
        except OwnerCredentialError as e:
            _rollback_init()
            return None, {"ok": False, "status": e.status,
                          "message": str(e), "path": str(path)}
        except Exception as e:
            _rollback_init()
            return None, {"ok": False, "status": "init_failed",
                          "message": f"{type(e).__name__}: {e}",
                          "path": str(path)}

    # file exists -> must decrypt and match DB rows exactly
    try:
        clients_map = _decrypt_file(path)
    except OwnerCredentialError as e:
        return None, {"ok": False, "status": e.status,
                      "message": str(e), "path": str(path)}
    by_role: dict[str, list[dict]] = {r: [] for r in OWNER_ROLES}
    for row in rows:
        if row["credential_type"] in by_role:
            by_role[row["credential_type"]].append(row)
    for role in OWNER_ROLES:
        match = by_role.get(role) or []
        if len(match) != 1:
            return None, {
                "ok": False, "status": "mismatch",
                "message": (f"凭据文件与数据库不一致: 角色 {role} 有 "
                            f"{len(match)} 条有效 owner 记录；不会静默重建。"
                            "请运行 `lithub client recover-owner`"),
                "path": str(path)}
        row = match[0]
        entry = clients_map[role]
        if (row["client_id"] != entry["client_id"]
                or row["token_hash"] != clients_mod.token_hash(entry["token"])):
            return None, {
                "ok": False, "status": "mismatch",
                "message": (f"凭据文件与数据库不一致(角色 {role} 的 client_id "
                            "或 token 不匹配)；不会静默重建。请运行 "
                            "`lithub client recover-owner`"),
                "path": str(path)}
    cred = OwnerCredential(clients=clients_map, source=str(path))
    return cred, {"ok": True, "status": "ready", "path": str(path),
                  "client_ids": {r: clients_map[r]["client_id"]
                                 for r in OWNER_ROLES}}


def inspect_owner_credentials(cfg, db, *, root: Path | str | None = None) -> dict:
    """Read-only owner-credential status for doctor (never writes/creates).

    status: not_initialized | ready | missing | corrupt | mismatch |
            dpapi_unavailable | schema_missing
    """
    root_p = Path(root) if root is not None else _root_of(cfg)
    path = credential_path(root_p)
    try:
        rows_all = clients_mod.list_owner_rows(db, active_only=False)
    except clients_mod.ClientError as e:
        return {"ok": False, "status": "schema_missing", "message": str(e),
                "path": str(path)}
    except Exception as e:
        return {"ok": False, "status": "db_error",
                "message": f"{type(e).__name__}: {e}", "path": str(path)}
    active = [r for r in rows_all if not r.get("revoked_at")]
    if not rows_all and not active and not path.is_file():
        return {"ok": True, "status": "not_initialized", "path": str(path),
                "message": "尚无 owner 凭据(首次启动时初始化)"}
    if not path.is_file():
        return {"ok": False, "status": "missing", "path": str(path),
                "message": ("数据库已有 owner 凭据记录，但凭据文件缺失；不会静默重建。"
                            "请在服务停止且无写锁时运行 `lithub client recover-owner`")}
    try:
        clients_map = _decrypt_file(path)
    except OwnerCredentialError as e:
        return {"ok": False, "status": e.status, "path": str(path),
                "message": str(e)}
    by_role: dict[str, list[dict]] = {r: [] for r in OWNER_ROLES}
    for row in active:
        if row["credential_type"] in by_role:
            by_role[row["credential_type"]].append(row)
    for role in OWNER_ROLES:
        match = by_role.get(role) or []
        if len(match) != 1:
            return {"ok": False, "status": "mismatch", "path": str(path),
                    "message": (f"凭据文件与数据库不一致: 角色 {role} 有 "
                                f"{len(match)} 条有效 owner 记录；请运行 "
                                "`lithub client recover-owner`")}
        row = match[0]
        entry = clients_map[role]
        if (row["client_id"] != entry["client_id"]
                or row["token_hash"] != clients_mod.token_hash(entry["token"])):
            return {"ok": False, "status": "mismatch", "path": str(path),
                    "message": (f"凭据文件与数据库不一致(角色 {role})；"
                                "请运行 `lithub client recover-owner`")}
    return {"ok": True, "status": "ready", "path": str(path),
            "client_ids": {r: clients_map[r]["client_id"] for r in OWNER_ROLES}}


def _tty_default() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty()
                    and sys.stdout is not None and sys.stdout.isatty())
    except Exception:
        return False


def recover_owner(root: Path | str, *, db_path: Path | str | None = None,
                  is_tty: bool | None = None, input_fn=None,
                  output_fn=None, app_version: str = "",
                  service_alive: bool | None = None) -> dict[str, Any]:
    """Explicit offline recovery of owner credentials.

    Requirements: the service must be stopped (no live write lock), a real
    TTY is required, and the human must type ``recover-owner`` to confirm.
    The old credential file is backed up (DPAPI-encrypted), old owner rows are
    revoked, fresh owner rows + file are written.  Never call this from the
    running service.
    """
    from ..core import lock as lock_mod

    root_p = Path(root).resolve()
    out = {"ok": False, "status": "refused", "reason": "",
           "credential_file": str(credential_path(root_p))}
    if service_alive is True:
        out["reason"] = "service_running"
        out["message"] = "服务仍在运行；请先停止服务再执行 recover-owner"
        return out
    probe = lock_mod.probe_lock(root_p)
    if probe.get("held") is not False:
        out["reason"] = "lock_held" if probe.get("held") else "lock_unknown"
        out["holder"] = probe.get("holder")
        out["message"] = ("写锁被活进程持有: "
                          + lock_mod.describe_holder(probe.get("holder")))
        return out
    tty = _tty_default() if is_tty is None else bool(is_tty)
    if not tty:
        out["reason"] = "not_a_tty"
        out["message"] = "recover-owner 需要真实交互终端(TTY)；非交互一律拒绝"
        return out
    write = output_fn or (lambda s: print(s, flush=True))
    write("即将恢复 owner 凭据:")
    write(f"  数据根: {root_p}")
    write("  旧的凭据文件会改名备份(.bak-<时间>); 旧的 owner 记录会被吊销;")
    write("  新的 desktop_owner / cli_owner 凭据将写入数据库和 DPAPI 文件。")
    write(f"请输入 {RECOVER_CONFIRM_WORD} 确认:")
    reader = input_fn or input
    try:
        answer = reader("> ")
    except (EOFError, KeyboardInterrupt):
        answer = ""
    if str(answer).strip() != RECOVER_CONFIRM_WORD:
        out["reason"] = "not_confirmed"
        out["message"] = "未确认，未做任何修改"
        return out

    from .. import config as config_mod
    from ..core.bootstrap import bootstrap as _unused  # noqa: F401 (module loaded)
    from ..db import Database

    try:
        cfg = config_mod.Config.load(root_p, write_local=False)
    except Exception as e:
        out["reason"] = "config_invalid"
        out["message"] = f"{type(e).__name__}: {e}"
        return out
    dbp = Path(db_path) if db_path is not None else cfg.db_path()
    if not dbp.is_absolute():
        dbp = root_p / dbp
    if not dbp.is_file():
        out["reason"] = "db_missing"
        out["message"] = f"数据库不存在: {dbp}"
        return out
    try:
        lease = lock_mod.acquire_write_lease(root_p, dbp,
                                             app_version=app_version)
    except lock_mod.LockError as e:
        out["reason"] = "lock_held"
        out["message"] = str(e)
        return out
    db = None
    try:
        db = Database.open_write(dbp, lease=lease, root=root_p)
        db._conn  # verify schema / open
        try:
            db._conn.execute("SELECT 1 FROM api_clients LIMIT 1").fetchone()
        except Exception as e:
            out["reason"] = "schema_missing"
            out["message"] = f"api_clients 表不存在: {e}"
            return out
        ts = _now()
        # generate new owner tokens first (in memory)
        fresh: dict[str, dict] = {}
        for role in OWNER_ROLES:
            token = clients_mod.new_token()
            fresh[role] = {"client_id": clients_mod.new_client_id(role),
                           "token": token}
        data = _encrypt_clients(fresh)
        path = credential_path(root_p)
        backup_path: Path | None = None
        if path.is_file():
            stamp = time.strftime("%Y%m%d-%H%M%S")
            backup_path = path.with_name(f"{path.name}.bak-{stamp}")
            n = 1
            while backup_path.exists():
                backup_path = path.with_name(f"{path.name}.bak-{stamp}-{n}")
                n += 1
            shutil.copy2(path, backup_path)
        wrote_file = False
        try:
            with db.tx() as c:
                cur = c.execute(
                    "UPDATE api_clients SET revoked_at=? WHERE "
                    "credential_type IN ('desktop_owner','cli_owner') AND "
                    "revoked_at IS NULL", (ts,))
                revoked = int(cur.rowcount or 0)
                for role in OWNER_ROLES:
                    label = ("桌面 app 所有者凭据" if role == "desktop_owner"
                             else "CLI 所有者凭据")
                    c.execute(
                        "INSERT INTO api_clients(client_id, name, token_hash, "
                        "scopes, credential_type, created_at, last_used_at, "
                        "revoked_at) VALUES(?,?,?,?,?,?,NULL,NULL)",
                        (fresh[role]["client_id"], label,
                         clients_mod.token_hash(fresh[role]["token"]),
                         json.dumps(list(scopes_mod.OWNER_SCOPES),
                                    ensure_ascii=False),
                         role, ts))
                _atomic_write(path, data)
                wrote_file = True
        except Exception:
            if wrote_file and backup_path is not None and backup_path.is_file():
                try:
                    shutil.copy2(backup_path, path)
                except OSError:
                    pass
            raise
        out.update({
            "ok": True, "status": "recovered", "reason": "",
            "credential_file": str(path),
            "backup_file": str(backup_path) if backup_path else None,
            "client_ids": {r: fresh[r]["client_id"] for r in OWNER_ROLES},
            "revoked_owner_rows": revoked,
        })
        return out
    except OwnerCredentialError as e:
        out["reason"] = e.status
        out["message"] = str(e)
        return out
    except Exception as e:
        out["reason"] = "failed"
        out["message"] = f"{type(e).__name__}: {e}"
        return out
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        try:
            lease.release()
        except Exception:
            pass
