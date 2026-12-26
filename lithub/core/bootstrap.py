"""The single startup context for every LiteratureHub entry point.

All entry points (``python -m lithub`` / ``lithub.desktop`` / ``uvicorn
lithub.main:app`` lifespan / frozen exe / test fixtures) obtain one
:class:`AppContext` from :func:`bootstrap`:

* ``mode="write"`` - take the OS write lock (``data/.lithub.lock``), create
  the first-use local config from the shipped example, open the database
  through :meth:`Database.open_write` with the held :class:`WriteLease`,
  attach the AssetStore/maintenance facade and the owner credential state.
* ``mode="read"`` - never takes the lock, never creates ``data/``, the lock
  file or ``config.local.json``, never writes the database (mode=ro +
  query_only).  Usable while another process holds the write lock.

Importing this module has no side effects; nothing touches the real data
root until :func:`bootstrap` is called with it.
"""
from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .lock import WriteLease, acquire_write_lease
from ..task_manager import TaskManager
from ..auth.ui_sessions import UiSessionRegistry
from ..auth.cli_tty import CliTtyRegistry


class BootstrapError(RuntimeError):
    """Bootstrap failed; ``code``/``status_code`` map to the API envelope."""

    def __init__(self, message: str, *, code: str = "BOOTSTRAP_FAILED",
                 status_code: int = 500, details: Any = None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class AppContext:
    root: Path
    db_path: Path
    mode: str                       # "write" | "read"
    read_only: bool
    boot_id: str
    cfg: Any                        # lithub.config.Config
    db: Any                         # lithub.db.Database | None (read: may be None)
    asset_store: Any                # lithub.asset_store.AssetStore | None
    maintenance: Any                # lithub.maintenance module facade
    task_manager: TaskManager
    lock: WriteLease | None
    app_version: str
    started_at: str
    command: str = ""
    owner: Any = None               # auth.owner.OwnerCredential | None
    owner_status: dict | None = None
    ui_sessions: Any = None         # auth.ui_sessions.UiSessionRegistry
    cli_tty: Any = None             # auth.cli_tty.CliTtyRegistry
    tool_requests_revoked: list = field(default_factory=list)
    startup_notes: dict = field(default_factory=dict)
    closed: bool = False
    _close_lock: threading.Lock = field(default_factory=threading.Lock,
                                        repr=False, compare=False)

    @property
    def lease(self) -> WriteLease | None:
        return self.lock

    @property
    def boot(self) -> str:
        return self.boot_id

    def require_db(self):
        if self.db is None:
            raise BootstrapError(
                "database is not available in this context "
                f"({self.db_path})", code="DB_NOT_FOUND", status_code=404)
        return self.db

    def close(self) -> None:
        """Idempotent: stop TaskManager (cancel/join workers + heartbeat) ->
        close DB -> clear JSON -> release OS lock -> clear the active context."""
        with self._close_lock:
            if self.closed:
                return
            self.closed = True
        tm = self.task_manager
        if tm is not None:
            try:
                tm.close(wait_timeout=5.0)
            except Exception:
                pass
        if self.db is not None:
            try:
                self.db.close()
            except Exception:
                pass
        if self.ui_sessions is not None:
            try:
                self.ui_sessions.clear()
            except Exception:
                pass
        if self.cli_tty is not None:
            try:
                self.cli_tty.clear()
            except Exception:
                pass
        if self.lock is not None:
            try:
                self.lock.release()
            except Exception:
                pass
        _clear_active(self)


_ACTIVE_LOCK = threading.RLock()
_ACTIVE: AppContext | None = None


def current_context() -> AppContext | None:
    """The active process-wide AppContext (None before bootstrap)."""
    with _ACTIVE_LOCK:
        return _ACTIVE


def require_context() -> AppContext:
    ctx = current_context()
    if ctx is None or ctx.closed:
        raise BootstrapError(
            "no active AppContext: call lithub.core.bootstrap.bootstrap() "
            "or let the app lifespan start it", code="NO_CONTEXT",
            status_code=503)
    return ctx


def _sync_main_globals(ctx: AppContext | None) -> None:
    """Keep lithub.main.cfg/db pointed at the active context (no second conn)."""
    import sys
    m = sys.modules.get("lithub.main")
    hook = getattr(m, "_set_context_globals", None) if m is not None else None
    if hook is not None:
        try:
            hook(ctx)
        except Exception:
            pass


def activate_context(ctx: AppContext) -> AppContext:
    global _ACTIVE
    with _ACTIVE_LOCK:
        _ACTIVE = ctx
    _sync_main_globals(ctx)
    return ctx


def _clear_active(ctx: AppContext | None = None) -> None:
    global _ACTIVE
    cleared = False
    with _ACTIVE_LOCK:
        if ctx is None or _ACTIVE is ctx:
            _ACTIVE = None
            cleared = True
    if cleared:
        _sync_main_globals(None)


def clear_active_context(ctx: AppContext | None = None) -> None:
    _clear_active(ctx)


def close_context(ctx: AppContext | None = None) -> None:
    target = ctx if ctx is not None else current_context()
    if target is not None:
        target.close()


def _build_asset_store(cfg, db, root: Path):
    if db is None:
        return None
    from ..asset_store import AssetStore
    return AssetStore(cfg, db, root=root)


def _ensure_owner(cfg, db, root: Path) -> tuple[Any, dict]:
    """Initialise or load the DPAPI-protected owner credentials.

    Never silently rebuilds when the DB already has owner rows but the
    credential file is missing/corrupt/mismatched: raises BootstrapError with
    code OWNER_CREDENTIAL_LOST (recover with ``lithub client recover-owner``).
    """
    try:
        from ..auth import owner as owner_mod
    except Exception as e:                       # pragma: no cover
        return None, {"ok": False, "status": "unavailable",
                      "message": f"{type(e).__name__}: {e}"}
    return owner_mod.ensure_owner_credentials(cfg, db, root=root)


def _protected_real_roots() -> list[Path]:
    """The real data-root candidates protected from accidental write bootstrap.

    Computed from the real package / executable location (NOT from a possibly
    monkeypatched ``config.default_root``): tests and probes routinely point
    ``default_root`` at a temporary folder, and that must never make the temp
    database look like the user's real library.
    """
    from .. import config as cfgmod
    import sys
    if cfgmod.frozen():
        program = Path(sys.executable).resolve().parent
        if (program / "installed.flag").is_file():
            return [program, cfgmod.default_root()]
        return [program]
    return [Path(cfgmod.__file__).resolve().parent.parent]


def _canonical_library_key(value: Path | str) -> str:
    """Canonical comparison key for the real-library guard.

    ``Path.resolve()`` keeps a Windows ``\\\\?\\`` long-path prefix, so the
    same database spelled with that prefix must compare equal to its plain
    path.  Strip the prefix before resolving and use the same normalised
    (separator / Unicode / case-folded) absolute key on both sides - mirroring
    ``lithub.migrations.v1_to_v2._canonical_library_path``.
    """
    from .. import pathnorm
    s = pathnorm.strip_long_prefix(str(value))
    try:
        resolved = Path(s).resolve()
    except OSError:
        resolved = Path(s)
    return pathnorm.normalize_abs_path(str(resolved))


def _protected_real_library(db_path: Path) -> bool:
    """True when ``db_path`` is the user's real library database.

    Protects ``<real root>/data/library5r.db`` and any database path listed in
    the real root's ``config/config.local.json``.  Read-only: never opens the
    database or creates anything.
    """
    from .. import pathnorm
    try:
        target = _canonical_library_key(db_path)
    except Exception:
        return False
    for root in _protected_real_roots():
        try:
            root_s = pathnorm.strip_long_prefix(str(root))
            try:
                root_p = Path(root_s).resolve()
            except OSError:
                root_p = Path(root_s).absolute()
        except Exception:
            continue
        candidates = [root_p / "data" / "library5r.db"]
        from .libraries import profile
        if (root_p / "library.json").is_file():
            candidates.append(root_p / "data" / "library.db")
        local = profile(root_p) / "config" / "config.local.json"
        try:
            if local.is_file():
                import json as _json
                raw = _json.loads(local.read_text(encoding="utf-8-sig"))
                db_cfg = ((raw.get("database") or {}).get("path")
                          if isinstance(raw, dict)
                          and isinstance(raw.get("database"), dict) else None)
                if db_cfg:
                    p = Path(pathnorm.strip_long_prefix(str(db_cfg)))
                    candidates.append(p if p.is_absolute() else root_p / p)
        except Exception:
            pass
        for cand in candidates:
            try:
                if _canonical_library_key(cand) == target:
                    return True
            except Exception:
                continue
    return False


def _protected_real_root(root: Path | str) -> bool:
    """True when a write-mode data root is inside a protected real root.

    Even if the caller supplies an alternate ``db_path`` (e.g. another drive
    or temp file), bootstrapping with the real data root would still create
    ``<real root>/data/.lithub.lock`` and might write config/secrets there.
    Reject the root itself before taking any lock/file action.
    """
    try:
        root_key = _canonical_library_key(root)
    except Exception:
        return False
    if not root_key:
        return False
    for protected in _protected_real_roots():
        try:
            pkey = _canonical_library_key(protected)
        except Exception:
            continue
        if not pkey:
            continue
        if root_key == pkey or root_key.startswith(pkey.rstrip("/") + "/"):
            return True
    return False


def bootstrap(root: Path | str | None = None, *, mode: str = "write",
              command: str = "", db_path: Path | str | None = None,
              require_db: bool = False, ensure_config: bool = True,
              activate: bool = True,
              ensure_owner: bool = True,
              allow_real_data: bool = False) -> AppContext:
    """Create the unique AppContext for ``root`` (see module docstring).

    Write mode refuses the protected real library database (the real
    ``data/library5r.db`` / any database path configured under the real data
    root) unless ``allow_real_data=True`` is passed by an explicit user entry
    point.  This keeps tests, probes and accidental ``TestClient(app)``
    startups from mutating real user data; maintenance/CLI real-library
    decisions stay guarded elsewhere with the same explicit opt-in.
    """
    if mode not in ("write", "read"):
        raise ValueError(f"unknown bootstrap mode: {mode!r}")
    from .. import config as config_mod
    from .. import maintenance as maintenance_mod
    from .. import __version__ as product_version

    root_p = Path(root if root is not None else config_mod.default_root()).resolve()
    started_at = _now_iso()
    boot_id = uuid.uuid4().hex

    if mode == "read":
        try:
            cfg = config_mod.Config.load(root_p, write_local=False)
        except Exception as e:
            raise BootstrapError(
                f"cannot load config under {root_p}: {type(e).__name__}: {e}",
                code="CONFIG_INVALID", status_code=500) from e
        dbp = Path(db_path) if db_path is not None else cfg.db_path()
        if not dbp.is_absolute():
            dbp = root_p / dbp
        db = None
        if dbp.is_file():
            from ..db import Database, DatabaseNotFoundError
            try:
                db = Database.open_read(dbp, root=root_p)
            except DatabaseNotFoundError:
                db = None
            except Exception as e:
                raise BootstrapError(
                    f"cannot open database read-only ({dbp}): "
                    f"{type(e).__name__}: {e}",
                    code="DB_UNREADABLE", status_code=500) from e
        elif require_db:
            raise BootstrapError(f"database not found: {dbp}",
                                 code="DB_NOT_FOUND", status_code=404)
        ctx = AppContext(
            root=root_p, db_path=dbp, mode="read", read_only=True,
            boot_id=boot_id, cfg=cfg, db=db,
            asset_store=_build_asset_store(cfg, db, root_p),
            maintenance=maintenance_mod, task_manager=None,
            lock=None, app_version=product_version, started_at=started_at,
            command=command, owner=None,
            owner_status={"ok": True, "status": "read_only"},
            ui_sessions=UiSessionRegistry(boot_id),
            cli_tty=CliTtyRegistry(boot_id))
        ctx.task_manager = TaskManager(ctx=ctx)
        if activate:
            activate_context(ctx)
        return ctx

    # ---- write mode ------------------------------------------------------
    try:
        cfg0 = config_mod.Config.load(root_p, write_local=False)
    except Exception as e:
        raise BootstrapError(
            f"cannot load config under {root_p}: {type(e).__name__}: {e}",
            code="CONFIG_INVALID", status_code=500) from e
    dbp = Path(db_path) if db_path is not None else cfg0.db_path()
    if not dbp.is_absolute():
        dbp = root_p / dbp
    if not allow_real_data:
        protected_root = _protected_real_root(root_p)
        if protected_root or _protected_real_library(dbp):
            what = (f"protected real library data root {root_p} (db={dbp})"
                    if protected_root else
                    f"protected real library database {dbp} (root={root_p})")
            raise BootstrapError(
                f"refusing write-mode bootstrap on the {what}; use a temporary "
                "copy / --data-root for tests and probes, and pass "
                "allow_real_data=True only from an explicit user entry point",
                code="REAL_LIBRARY_REFUSED", status_code=409,
                details={"root": str(root_p), "db_path": str(dbp),
                         "mode": "write"})

    # Do not initialise owner rows or start recovery on a legacy/foreign DB.
    if dbp.is_file() and dbp.stat().st_size:
        from ..migrations import check_migration
        before = check_migration(dbp, root=root_p, allow_real_data=True)
        if not before.get("ok") or before.get("schema_version") != 2:
            raise BootstrapError(
                "数据库需要检查或升级，请先运行 migrate --check",
                code="SCHEMA_MIGRATION_REQUIRED", status_code=409, details=before)
    lock = acquire_write_lease(root_p, dbp, app_version=product_version,
                               boot_id=boot_id, mode="write")
    db = None
    try:
        if ensure_config:
            cfg = config_mod.Config.load(root_p, write_local=True)
        else:
            cfg = cfg0
        from ..db import Database
        db = Database.open_write(dbp, lease=lock, root=root_p)
        asset_store = _build_asset_store(cfg, db, root_p)
        owner = None
        owner_status: dict | None = {"ok": True, "status": "skipped"}
        if ensure_owner:
            owner, owner_status = _ensure_owner(cfg, db, root_p)
            if owner_status and not owner_status.get("ok", False):
                if (owner_status.get("status") == "schema_missing"
                        or owner_status.get("code") == "SCHEMA_MIGRATION_REQUIRED"):
                    raise BootstrapError(
                        owner_status.get("message") or
                        "api_clients table is missing; run `lithub migrate --check` "
                        "/ `lithub migrate --apply` first",
                        code="SCHEMA_MIGRATION_REQUIRED", status_code=409,
                        details={"owner_status": owner_status})
                raise BootstrapError(
                    owner_status.get("message") or
                    "owner credential file is missing/corrupt while the database "
                    "already has owner rows; run `lithub client recover-owner` "
                    "with the service stopped (never silently rebuilt)",
                    code="OWNER_CREDENTIAL_LOST", status_code=409,
                    details={"owner_status": owner_status})
        ctx = AppContext(
            root=root_p, db_path=dbp, mode="write", read_only=False,
            boot_id=lock.boot_id, cfg=cfg, db=db, asset_store=asset_store,
            maintenance=maintenance_mod, task_manager=None,
            lock=lock, app_version=product_version, started_at=started_at,
            command=command, owner=owner, owner_status=owner_status,
            ui_sessions=UiSessionRegistry(lock.boot_id),
            cli_tty=CliTtyRegistry(lock.boot_id))
        tm = TaskManager(ctx=ctx)
        ctx.task_manager = tm
        # service restart invalidates every unfinished tool request/ticket
        try:
            from ..services import tooling as tooling_service
            ctx.tool_requests_revoked = tooling_service.revoke_stale_requests(
                db, lock.boot_id)
        except Exception as e:
            ctx.startup_notes["tooling"] = f"{type(e).__name__}: {e}"
        # write-mode recovery + 15s heartbeat (never auto-starts recovered tasks)
        try:
            tm.start()
        except Exception as e:
            ctx.startup_notes["task_manager"] = f"{type(e).__name__}: {e}"
        if activate:
            activate_context(ctx)
        return ctx
    except BaseException:
        try:
            if "ctx" in locals() and ctx is not None and ctx.task_manager is not None:
                ctx.task_manager.close(wait_timeout=0.5)
        except Exception:
            pass
        if db is not None:
            try:
                db.close()
            except Exception:
                pass
        try:
            lock.release()
        except Exception:
            pass
        raise
