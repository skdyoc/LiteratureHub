"""OS-backed write lock and :class:`WriteLease` for a LiteratureHub data root.

One writer per data root.  The **OS file lock is the authority** whether a
writer is alive; the JSON at the start of ``data/.lithub.lock`` is only a
human-readable description of the current holder (pid / hostname / started_at
/ mode / heartbeat).  A stale or corrupt JSON never blocks a new process that
can take the OS lock; a live OS lock always refuses a second writer.

Windows: ``msvcrt.locking`` on one byte at offset 1 MiB (not byte 0 - a lock
at byte 0 makes other processes' plain reads of the JSON fail).  POSIX:
``fcntl.flock``.  The lock is non-blocking: a busy lock is reported at once,
never waited out.

The JSON is rewritten in place on the same file descriptor (no atomic replace,
which would swap the inode and lose the lock), and cleared while the OS lock
is still held on release - never after unlocking.
"""
from __future__ import annotations

import getpass
import json
import os
import socket
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOCK_FILE_NAME = ".lithub.lock"
LOCK_SCHEMA_VERSION = 1
HEARTBEAT_INTERVAL = 10.0
_LOCK_OFFSET = 1 << 20          # 1 MiB: byte 0 stays readable/writable JSON
_LOCK_BYTES = 1
_JSON_MAX = 65536


class LockError(RuntimeError):
    """Base for lock / lease failures."""


class LockHeldError(LockError):
    """A live process holds the write lock (or the same process already has it)."""

    def __init__(self, message: str, *, holder: dict | None = None,
                 lock_path: Path | str | None = None):
        super().__init__(message)
        self.holder = holder
        self.lock_path = str(lock_path) if lock_path is not None else None


class LeaseError(LockError):
    """A write operation ran without a valid, still-held write lease."""


class WriteLeaseRequired(LeaseError):
    """A write connection/operation was attempted without a WriteLease."""


class LeaseMismatch(LeaseError):
    """The lease does not cover the database/root the caller is writing to."""


class LockUnavailableError(LockError):
    """The lock file could not be opened or locked for an OS-level reason."""


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def lock_path_for(root: Path | str) -> Path:
    return Path(root) / "data" / LOCK_FILE_NAME


def _resolve_lock_path(root_or_path: Path | str) -> Path:
    p = Path(root_or_path)
    if p.name == LOCK_FILE_NAME:
        return p
    return lock_path_for(p)


def process_start_utc(pid: int | None = None) -> str:
    """Best-effort process start time (psutil when available), ISO UTC."""
    try:
        import psutil
        ct = psutil.Process(pid or os.getpid()).create_time()
        return datetime.fromtimestamp(ct, timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return ""


def _read_json_text(path: Path) -> tuple[str, dict | None, bool]:
    """(status, holder, readable): status in missing|empty|ok|corrupt."""
    try:
        with open(path, "rb") as f:
            raw = f.read(_JSON_MAX)
    except FileNotFoundError:
        return "missing", None, True
    except OSError:
        return "corrupt", None, False
    text = raw.replace(b"\x00", b"").strip()
    if not text:
        return "empty", None, True
    try:
        obj = json.loads(text.decode("utf-8", "replace"))
    except (ValueError, UnicodeError):
        return "corrupt", None, True
    if not isinstance(obj, dict):
        return "corrupt", None, True
    return "ok", obj, True


def read_lock_info(root_or_path: Path | str) -> dict | None:
    """The holder JSON, or None when missing/empty/corrupt.  Read-only."""
    path = _resolve_lock_path(root_or_path)
    status, holder, _ = _read_json_text(path)
    if status == "ok":
        return holder
    return None


def _os_lock(fd: int, *, blocking: bool = False) -> bool:
    """Try to take the platform lock on ``fd``.  True = acquired."""
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            mode = msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK
            try:
                msvcrt.locking(fd, mode, _LOCK_BYTES)
            except OSError:
                return False
            return True
        import fcntl
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(fd, flags)
        except OSError:
            return False
        return True
    except OSError:
        return False


def _os_unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt
            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, _LOCK_BYTES)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass


def _clear_fd_json(fd: int) -> None:
    """Truncate the JSON region while the OS lock is held."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.ftruncate(fd, 0)
        try:
            os.fsync(fd)
        except OSError:
            pass
    except OSError:
        pass


def _write_fd_json(fd: int, holder: dict) -> None:
    data = json.dumps(holder, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")
    os.lseek(fd, 0, os.SEEK_SET)
    written = 0
    while written < len(data):
        written += os.write(fd, data[written:])
    os.ftruncate(fd, len(data))
    try:
        os.fsync(fd)
    except OSError:
        pass


def describe_holder(holder: dict | None) -> str:
    if not holder:
        return "holder unknown (lock JSON missing or corrupt)"
    return (f"pid={holder.get('pid', '?')} host={holder.get('hostname', '?')} "
            f"started_at={holder.get('started_at', '?')} "
            f"mode={holder.get('mode', '?')} "
            f"boot_id={holder.get('boot_id', '?')}")


def _in_process_registry() -> tuple[threading.Lock, dict[str, "WriteLease"]]:
    lock = _REGISTRY_LOCK
    return lock, _ACTIVE_LEASES


_REGISTRY_LOCK = threading.Lock()
_ACTIVE_LEASES: dict[str, "WriteLease"] = {}


def _registry_key(lock_path: Path) -> str:
    try:
        resolved = lock_path.resolve()
    except OSError:
        resolved = lock_path.absolute()
    return os.path.normcase(str(resolved))


class WriteLease:
    """Held write lease: OS lock + in-process registration + heartbeat."""

    def __init__(self, *, root: Path, lock_path: Path, db_path: Path,
                 boot_id: str, app_version: str, mode: str,
                 heartbeat_interval: float = HEARTBEAT_INTERVAL):
        self.root = Path(root)
        self.lock_path = Path(lock_path)
        self.db_path = Path(db_path)
        self.boot_id = boot_id
        self.instance = boot_id
        self.app_version = app_version
        self.mode = mode
        self.pid = os.getpid()
        self.acquired_at = now_iso()
        self.heartbeat_interval = float(heartbeat_interval or HEARTBEAT_INTERVAL)
        self.fd: int | None = None
        self.released = False
        self.last_error = ""
        self.holder: dict[str, Any] = {}
        self._stop = threading.Event()
        self._hb_thread: threading.Thread | None = None
        self._registry_key = _registry_key(self.lock_path)

    # -- lifecycle ---------------------------------------------------------
    def _start_heartbeat(self) -> None:
        def _beat() -> None:
            while not self._stop.wait(self.heartbeat_interval):
                if self.released:
                    break
                self.heartbeat()
        self._hb_thread = threading.Thread(target=_beat, daemon=True,
                                           name="lithub-lock-heartbeat")
        self._hb_thread.start()

    def heartbeat(self) -> None:
        if self.released or self.fd is None:
            return
        try:
            hb = now_iso()
            self.holder["last_heartbeat"] = hb
            _write_fd_json(self.fd, self.holder)
        except Exception as e:      # never release automatically
            self.last_error = f"{type(e).__name__}: {e}"
            try:
                print(f"[lock] heartbeat write failed: {self.last_error}",
                      file=sys.stderr)
            except Exception:
                pass

    def assert_held(self) -> None:
        if self.released or self.fd is None:
            raise LeaseError(
                f"write lease for {self.lock_path} was released; "
                "no write operation is allowed without a held WriteLease")
        if os.getpid() != self.pid:
            raise LeaseError("write lease belongs to another process")

    def release(self) -> None:
        """Idempotent: stop heartbeat, clear JSON while locked, unlock, close."""
        if self.released:
            return
        self.released = True
        self._stop.set()
        th = self._hb_thread
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=max(1.0, min(self.heartbeat_interval, 5.0)))
        fd = self.fd
        if fd is not None:
            # Clear the JSON BEFORE releasing the OS lock (no race window).
            _clear_fd_json(fd)
            _os_unlock(fd)
            try:
                os.close(fd)
            except OSError:
                pass
            self.fd = None
        with _REGISTRY_LOCK:
            cur = _ACTIVE_LEASES.get(self._registry_key)
            if cur is self:
                _ACTIVE_LEASES.pop(self._registry_key, None)

    def __enter__(self) -> "WriteLease":
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _holder_for(lease: WriteLease) -> dict[str, Any]:
    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    return {
        "version": LOCK_SCHEMA_VERSION,
        "boot_id": lease.boot_id,
        "pid": lease.pid,
        "process_start_utc": process_start_utc(),
        "hostname": socket.gethostname(),
        "user": user,
        "app_version": lease.app_version,
        "started_at": lease.acquired_at,
        "last_heartbeat": lease.acquired_at,
        "mode": lease.mode,
    }


def acquire_write_lease(root: Path | str, db_path: Path | str | None = None, *,
                        app_version: str = "", boot_id: str | None = None,
                        mode: str = "write",
                        heartbeat_interval: float = HEARTBEAT_INTERVAL,
                        ensure_data_dir: bool = True) -> WriteLease:
    """Take the single-writer OS lock.  Non-blocking: raises LockHeldError."""
    root_p = Path(root)
    lock_path = lock_path_for(root_p)
    db_p = Path(db_path) if db_path is not None else root_p / "data" / "library.db"
    key = _registry_key(lock_path)
    with _REGISTRY_LOCK:
        existing = _ACTIVE_LEASES.get(key)
        if existing is not None and not existing.released:
            raise LockHeldError(
                "this process already holds the write lock for "
                f"{lock_path}: {describe_holder(existing.holder)}",
                holder=dict(existing.holder), lock_path=lock_path)
    if ensure_data_dir:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as e:
        raise LockUnavailableError(
            f"cannot open lock file {lock_path}: {type(e).__name__}: {e}") from e
    if not _os_lock(fd):
        status, holder, _ = _read_json_text(lock_path)
        try:
            os.close(fd)
        except OSError:
            pass
        raise LockHeldError(
            f"write lock is held by another live process: "
            f"{describe_holder(holder if status == 'ok' else None)} "
            f"(lock file {lock_path})",
            holder=holder if status == "ok" else None, lock_path=lock_path)

    lease = WriteLease(root=root_p, lock_path=lock_path, db_path=db_p,
                       boot_id=boot_id or uuid.uuid4().hex,
                       app_version=app_version, mode=mode,
                       heartbeat_interval=heartbeat_interval)
    lease.fd = fd
    lease.holder = _holder_for(lease)
    try:
        _write_fd_json(fd, lease.holder)
    except Exception as e:
        _clear_fd_json(fd)
        _os_unlock(fd)
        try:
            os.close(fd)
        except OSError:
            pass
        lease.fd = None
        lease.released = True
        raise LockUnavailableError(
            f"cannot write lock holder JSON to {lock_path}: {e}") from e
    with _REGISTRY_LOCK:
        _ACTIVE_LEASES[key] = lease
    lease._start_heartbeat()
    return lease


def probe_lock(root_or_path: Path | str) -> dict[str, Any]:
    """Read-only report: is the lock file present and is the OS lock held?

    Never modifies the file.  ``held`` is True/False (None when the check is
    inconclusive, e.g. the file cannot be opened for locking); ``stale`` means
    a JSON body exists although no live process holds the OS lock.
    """
    path = _resolve_lock_path(root_or_path)
    info: dict[str, Any] = {
        "path": str(path), "exists": path.exists(), "held": False,
        "holder": None, "stale": False, "corrupt": False, "empty": False,
        "readable": True, "note": "",
    }
    if not info["exists"]:
        return info
    status, holder, readable = _read_json_text(path)
    info["readable"] = readable
    if status == "ok":
        info["holder"] = holder
    elif status == "corrupt":
        info["corrupt"] = True
    elif status == "empty":
        info["empty"] = True
    if status == "missing":
        info["exists"] = False
        return info
    fd = None
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError as e:
        info["held"] = None
        info["note"] = f"cannot open lock file to probe: {type(e).__name__}: {e}"
        return info
    try:
        if _os_lock(fd):
            info["held"] = False
            _os_unlock(fd)
            info["stale"] = status in ("ok", "corrupt")
        else:
            info["held"] = True
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return info


def unlock_force(root_or_path: Path | str) -> dict[str, Any]:
    """Clear a stale lock file ONLY after proving the OS lock is free.

    A live OS lock is never touched (even if the JSON is corrupt or the
    heartbeat looks old): return status='held'.  Never creates data/ or the
    lock file.  Does not open the database.
    """
    path = _resolve_lock_path(root_or_path)
    result: dict[str, Any] = {
        "ok": True, "released": False, "status": "noop", "lock_path": str(path),
        "holder": None, "message": "no lock file present",
    }
    if not path.exists():
        return result
    status, holder, readable = _read_json_text(path)
    result["holder"] = holder if status == "ok" else None
    fd = None
    try:
        fd = os.open(str(path), os.O_RDWR)
    except OSError as e:
        return {"ok": False, "released": False, "status": "error",
                "lock_path": str(path), "holder": result["holder"],
                "message": f"cannot open lock file: {type(e).__name__}: {e}"}
    try:
        if not _os_lock(fd):
            return {"ok": False, "released": False, "status": "held",
                    "lock_path": str(path),
                    "holder": holder if status == "ok" else None,
                    "message": "write lock is held by a live process: "
                               + describe_holder(holder if status == "ok"
                                                 else None)}
        # We hold the OS lock => nobody alive owns it.  Clear the stale JSON
        # while still holding the lock, then unlock.
        _clear_fd_json(fd)
        _os_unlock(fd)
        return {"ok": True, "released": True, "status": "released",
                "lock_path": str(path),
                "holder": holder if status == "ok" else None,
                "message": "stale lock JSON cleared (OS lock was free)"}
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
