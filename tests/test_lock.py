"""OS write lock, WriteLease, read-only mode and Database open modes (2.0-b1).

Everything runs in pytest tmp_path; the real data/ directory is never touched.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from conftest import open_test_db
from lithub.core import lock as lock_mod
from lithub.core.bootstrap import bootstrap, current_context
from lithub.db import (Database, DatabaseNotFoundError, LegacyFilesReadOnlyError,
                       ReadOnlyViolation)
from lithub.core.lock import (LeaseError, LeaseMismatch, LockHeldError,
                              WriteLeaseRequired)


def _make_root(tmp_path: Path, name: str = "root") -> tuple[Path, Path]:
    from lithub.migrations import create_v1_database, migrate_database
    root = tmp_path / name
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    assert migrate_database(db, root=root)["ok"]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": 18765}}), encoding="utf-8")
    return root, db


REQUIRED_FIELDS = ("version", "boot_id", "pid", "process_start_utc",
                   "hostname", "user", "app_version", "started_at",
                   "last_heartbeat", "mode")


def test_lock_json_fields_and_release_clears_it(tmp_path):
    root, db = _make_root(tmp_path)
    ctx = bootstrap(root, mode="write", command="test-lock")
    try:
        lp = root / "data" / ".lithub.lock"
        assert lp.is_file()
        holder = json.loads(lp.read_text(encoding="utf-8"))
        assert set(REQUIRED_FIELDS) <= set(holder)
        assert holder["version"] == 1 and holder["mode"] == "write"
        assert holder["boot_id"] == ctx.boot_id
        assert holder["pid"] == os.getpid()
        assert holder["started_at"] == holder["last_heartbeat"]
        assert holder["user"] and holder["hostname"]
        assert holder["app_version"]
        assert lock_mod.read_lock_info(root) == holder
        probe = lock_mod.probe_lock(root)
        assert probe["held"] is True and probe["holder"] == holder
        assert probe["stale"] is False and probe["corrupt"] is False
    finally:
        ctx.close()
    probe = lock_mod.probe_lock(root)
    assert probe["held"] is False
    assert lock_mod.read_lock_info(root) is None
    assert (root / "data" / ".lithub.lock").read_bytes() == b""
    # a cleanly released lock never blocks the next bootstrap
    ctx2 = bootstrap(root, mode="write", command="test-lock-2")
    assert ctx2.lock.holder["pid"] == os.getpid()
    ctx2.close()


def test_second_writer_refused_and_error_shows_pid_host_started(tmp_path):
    root, _ = _make_root(tmp_path)
    ctx = bootstrap(root, mode="write", command="owner-1")
    try:
        with pytest.raises(LockHeldError) as ei:
            bootstrap(root, mode="write", command="owner-2")
        msg = str(ei.value)
        h = ctx.lock.holder
        assert str(h["pid"]) in msg and h["hostname"] in msg
        assert h["started_at"] in msg
        assert ei.value.holder["boot_id"] == ctx.boot_id
    finally:
        ctx.close()
    ctx2 = bootstrap(root, mode="write", command="owner-3")
    ctx2.close()


_CHILD_HOLD = """
import os, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[3])
from lithub.core.lock import acquire_write_lease
root = Path(sys.argv[1]); db = Path(sys.argv[2])
lease = acquire_write_lease(root, db, app_version="child", heartbeat_interval=3600)
print("READY", flush=True)
stop = root / ".child-stop"
while not stop.exists():
    time.sleep(0.03)
os._exit(0)
"""


def test_os_lock_authority_across_processes_corrupt_json_and_crash_recovery(tmp_path):
    root, db = _make_root(tmp_path)
    repo = str(Path(__file__).resolve().parents[1])
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    proc = subprocess.Popen([sys.executable, "-B", "-c", _CHILD_HOLD,
                             str(root), str(db), repo],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, env=env)
    try:
        line = proc.stdout.readline().strip()
        assert line == "READY", proc.stderr.read()[-1000:]
        probe = lock_mod.probe_lock(root)
        child_pid = probe["holder"]["pid"]
        assert probe["held"] is True and child_pid != os.getpid()
        # corrupt the JSON while the live process still holds the OS lock
        lp = root / "data" / ".lithub.lock"
        lp.write_text("{broken json", encoding="utf-8")
        probe = lock_mod.probe_lock(root)
        assert probe["held"] is True and probe["corrupt"] is True
        with pytest.raises(LockHeldError):
            bootstrap(root, mode="write", command="blocked")
        # unlock --force must refuse while the OS lock is held, even corrupt
        res = lock_mod.unlock_force(root)
        assert res["status"] == "held" and res["released"] is False
        assert lp.read_text(encoding="utf-8") == "{broken json"
    finally:
        (root / ".child-stop").write_text("stop", encoding="utf-8")
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=20)
    # the OS released the lock with the dead process; stale/corrupt JSON remains
    probe = lock_mod.probe_lock(root)
    assert probe["held"] is False and probe["stale"] is True and probe["corrupt"] is True
    # acquiring the OS lock ignores/overwrites the corrupt JSON
    ctx = bootstrap(root, mode="write", command="after-crash")
    try:
        h = lock_mod.read_lock_info(root)
        assert h and h["pid"] == os.getpid() and h["mode"] == "write"
    finally:
        ctx.close()


def test_unlock_force_noop_stale_corrupt_live_and_released(tmp_path):
    root = tmp_path / "empty-root"
    res = lock_mod.unlock_force(root)
    assert res["ok"] and res["status"] == "noop" and not res["released"]
    assert not (root / "data").exists()          # never creates data/ or lock

    root, _ = _make_root(tmp_path, "root2")
    lp = root / "data" / ".lithub.lock"
    lp.write_text(json.dumps({"pid": 999999, "hostname": "old"}), encoding="utf-8")
    assert lock_mod.probe_lock(root)["stale"] is True
    res = lock_mod.unlock_force(root)
    assert res["status"] == "released" and lp.read_bytes() == b""

    lp.write_text("{not json", encoding="utf-8")
    assert lock_mod.probe_lock(root)["corrupt"] is True
    res = lock_mod.unlock_force(root)
    assert res["status"] == "released" and lp.read_bytes() == b""

    ctx = bootstrap(root, mode="write", command="live")
    try:
        h = ctx.lock.holder
        res = lock_mod.unlock_force(root)
        assert res["status"] == "held" and res["released"] is False
        assert res["holder"]["boot_id"] == h["boot_id"]
        live = json.loads(lp.read_text(encoding="utf-8"))
        assert live["boot_id"] == h["boot_id"]
    finally:
        ctx.close()
    assert lock_mod.probe_lock(root)["held"] is False


def test_read_only_bootstrap_works_while_lock_held_and_creates_nothing(tmp_path):
    root, db = _make_root(tmp_path)
    # sidecar-free DB: read-only open must not create -wal/-shm/-journal
    before = sorted(p.name for p in db.parent.iterdir())
    ctx_read = bootstrap(root, mode="read", command="read-only", activate=False)
    try:
        assert ctx_read.read_only and ctx_read.db is not None
        assert ctx_read.lock is None
        assert ctx_read.db.stats()["papers"] == 0
        with pytest.raises(ReadOnlyViolation):
            with ctx_read.db.tx():
                pass
        with pytest.raises(ReadOnlyViolation):
            ctx_read.db._conn.execute("INSERT INTO meta(key,value) VALUES('x','y')")
    finally:
        ctx_read.close()
    assert sorted(p.name for p in db.parent.iterdir()) == before
    assert not (root / "data" / ".lithub.lock").exists()

    # while a writer holds the lock, read mode still works (no wait, no refusal)
    ctx_write = bootstrap(root, mode="write", command="writer")
    try:
        side_before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                       for p in db.parent.iterdir() if p.is_file()}
        reader = bootstrap(root, mode="read", command="reader", activate=False)
        try:
            assert reader.db is not None
            assert reader.db.stats()["papers"] == 0
            assert len(reader.db.list_papers()) == 0
        finally:
            reader.close()
        # sidecar bytes untouched by the reader (it works on a private copy)
        for name, sha in side_before.items():
            p = db.parent / name
            if p.exists() and name != ".lithub.lock":
                assert hashlib.sha256(p.read_bytes()).hexdigest() == sha, name
    finally:
        ctx_write.close()

    # read mode on a fresh root creates no directories/config/db/lock at all
    fresh = tmp_path / "never-created"
    ctx_missing = bootstrap(fresh, mode="read", command="doctor", activate=False)
    try:
        assert ctx_missing.db is None and ctx_missing.lock is None
        assert ctx_missing.cfg.root == fresh.resolve()
    finally:
        ctx_missing.close()
    assert not fresh.exists()


def test_database_open_modes_lease_validation_and_structured_errors(tmp_path):
    root, db_path = _make_root(tmp_path)
    # no default unlocked constructor
    with pytest.raises(WriteLeaseRequired):
        Database(db_path)
    with pytest.raises(DatabaseNotFoundError):
        Database.open_read(tmp_path / "missing.db")
    assert not (tmp_path / "missing.db").exists()

    lease = lock_mod.acquire_write_lease(root, db_path, app_version="pytest")
    db = Database.open_write(db_path, lease=lease, root=root)
    try:
        assert db.stats()["papers"] == 0
        # a lease for another db/root is rejected
        other_db = tmp_path / "other.db"
        from lithub.migrations import create_v1_database
        create_v1_database(other_db)
        with pytest.raises(LeaseMismatch):
            Database.open_write(other_db, lease=lease, root=root)
        with pytest.raises(LeaseMismatch):
            Database.open_write(db_path, lease=lease, root=tmp_path / "other-root")
    finally:
        db.close()
        lease.release()
    # a released lease can no longer open or write a new connection...
    with pytest.raises(LeaseError):
        Database.open_write(db_path, lease=lease, root=root)
    # ...and releasing a lease mid-flight blocks further access/transactions
    lease2 = lock_mod.acquire_write_lease(root, db_path, app_version="pytest")
    db2 = Database.open_write(db_path, lease=lease2, root=root)
    _ = db2._conn
    lease2.release()
    with pytest.raises(LeaseError):
        _ = db2._conn
    with pytest.raises(LeaseError):
        with db2.tx():
            pass
    db2.close()

    # read-only connection refuses writes with ReadOnlyViolation
    rdb = Database.open_read(db_path, root=root)
    try:
        with pytest.raises(ReadOnlyViolation):
            with rdb.tx():
                pass
        with pytest.raises(ReadOnlyViolation):
            rdb._conn.execute("UPDATE papers SET title='x' WHERE id=1")
        with pytest.raises(ReadOnlyViolation):
            rdb._conn.execute("DELETE FROM papers")
        # SELECTs still work
        assert rdb._conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 0
    finally:
        rdb.close()


def test_legacy_files_view_write_maps_to_structured_error(tmp_path):
    root, db_path = _make_root(tmp_path)
    # insert a legacy file row through files_legacy + paper_assets? simplest:
    # write raw into files_legacy + paper_assets view source is complex; instead
    # insert through v1 schema before migration in a fresh root.
    root2 = tmp_path / "legacy"
    (root2 / "config").mkdir(parents=True)
    db2_path = root2 / "data" / "library.db"
    db2_path.parent.mkdir(parents=True)
    from lithub.migrations import create_v1_database, migrate_database
    create_v1_database(db2_path)
    con = sqlite3.connect(str(db2_path))
    try:
        con.execute("INSERT INTO papers(import_root, folder, created_at, updated_at) "
                    "VALUES('scan','P1','t','t')")
        con.execute("INSERT INTO files(paper_id, kind, path, rel_path, sha256, "
                    "size, mtime, status, created_at) VALUES(1,'pdf','C:/x.pdf',"
                    "'x.pdf','sha',10,'','indexed','t')")
        con.commit()
    finally:
        con.close()
    assert migrate_database(db2_path, root=root2)["ok"]
    db = open_test_db(db2_path, root=root2)
    try:
        with pytest.raises(LegacyFilesReadOnlyError) as ei:
            db._conn.execute("UPDATE files SET status='ignored' WHERE id=1")
        assert isinstance(ei.value, sqlite3.DatabaseError)
        assert ei.value.code == "LEGACY_FILES_READ_ONLY"
        assert ei.value.status_code == 409
        # executemany / executescript (connection and cursor APIs) must go
        # through the same translation
        cur = db._conn.cursor()
        for call in (
            lambda: db._conn.executemany(
                "UPDATE files SET status=? WHERE id=?", [("ignored", 1)]),
            lambda: db._conn.executescript(
                "UPDATE files SET status='ignored' WHERE id=1;"),
            lambda: cur.execute("UPDATE files SET status='ignored' WHERE id=1"),
            lambda: cur.executemany(
                "UPDATE files SET status=? WHERE id=?", [("ignored", 1)]),
            lambda: cur.executescript(
                "UPDATE files SET status='ignored' WHERE id=1;"),
        ):
            with pytest.raises(LegacyFilesReadOnlyError) as ei2:
                call()
            assert isinstance(ei2.value, sqlite3.DatabaseError)
            assert ei2.value.code == "LEGACY_FILES_READ_ONLY"
            assert ei2.value.status_code == 409
        assert db._conn.execute(
            "SELECT status FROM files WHERE id=1").fetchone()[0] == "indexed"
    finally:
        db.close()


def test_heartbeat_thread_updates_and_failure_never_releases(tmp_path, monkeypatch):
    root, db_path = _make_root(tmp_path)
    lease = lock_mod.acquire_write_lease(root, db_path, app_version="pytest",
                                         heartbeat_interval=0.05)
    try:
        h0 = lock_mod.read_lock_info(root)["last_heartbeat"]
        time.sleep(0.25)
        h1 = lock_mod.read_lock_info(root)["last_heartbeat"]
        assert h1 != h0
        # a failing heartbeat write records the error but keeps the OS lock
        real_write = lock_mod._write_fd_json

        def boom(fd, holder):
            raise OSError("disk full (simulated)")
        monkeypatch.setattr(lock_mod, "_write_fd_json", boom)
        lease.heartbeat()
        assert lease.last_error and not lease.released
        assert lock_mod.probe_lock(root)["held"] is True
        monkeypatch.setattr(lock_mod, "_write_fd_json", real_write)
        lease.assert_held()
    finally:
        lease.release()
        lease.release()          # idempotent
    assert lock_mod.probe_lock(root)["held"] is False


def test_write_bootstrap_refuses_protected_real_library_without_allow(tmp_path, monkeypatch):
    from lithub.core import bootstrap as core_boot
    root, db_path = _make_root(tmp_path, "protected-root")
    monkeypatch.setattr(core_boot, "_protected_real_roots", lambda: [root])
    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    before_mtime = db_path.stat().st_mtime_ns
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", command="probe")
    assert ei.value.code == "REAL_LIBRARY_REFUSED"
    assert ei.value.status_code == 409
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha
    assert db_path.stat().st_mtime_ns == before_mtime
    assert not (root / "data" / ".lithub.lock").exists()
    assert not (root / "secrets").exists()
    assert core_boot.current_context() is None

    # an explicit user entry point may pass allow_real_data=True (this is a
    # temp root marked protected; the real workspace data/ is never involved)
    ctx = core_boot.bootstrap(root, mode="write", command="user-entry",
                              allow_real_data=True)
    try:
        assert ctx.mode == "write" and ctx.owner_status["status"] == "initialized"
        assert (root / "secrets" / "owner_credential.dpapi").is_file()
    finally:
        ctx.close()
    from lithub.core.lock import probe_lock as _probe
    assert _probe(root)["held"] is False


def test_write_bootstrap_refuses_windows_long_prefix_spelling_of_protected_library(
        tmp_path, monkeypatch):
    """Regression for 2.0-b1 round 2: Path.resolve() keeps a Windows \\\\?\\
    prefix, so a prefixed spelling of the protected DB bypassed the guard."""
    from lithub.core import bootstrap as core_boot
    from lithub import pathnorm
    root, db_path = _make_root(tmp_path, "protected-long")
    monkeypatch.setattr(core_boot, "_protected_real_roots", lambda: [root])
    prefixed = Path(pathnorm.add_long_prefix(str(db_path)))
    assert str(prefixed).startswith("\\\\?\\")
    assert core_boot._protected_real_library(prefixed) is True
    before_sha = hashlib.sha256(db_path.read_bytes()).hexdigest()
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", db_path=prefixed,
                            ensure_owner=False, command="probe-long")
    assert ei.value.code == "REAL_LIBRARY_REFUSED"
    assert ei.value.status_code == 409
    assert hashlib.sha256(db_path.read_bytes()).hexdigest() == before_sha
    assert not (root / "data" / ".lithub.lock").exists()
    assert not (root / "secrets").exists()
    assert core_boot.current_context() is None


def test_write_bootstrap_refuses_protected_root_even_with_alternate_db_path(
        tmp_path, monkeypatch):
    """A write bootstrap rooted in the real data root must be refused even
    when the caller supplies an unrelated db_path (would otherwise write
    <real root>/data/.lithub.lock before any DB guard)."""
    from lithub.core import bootstrap as core_boot
    protected_root = tmp_path / "protected-real-root"
    protected_root.mkdir()
    other_db = tmp_path / "elsewhere" / "library.db"
    monkeypatch.setattr(core_boot, "_protected_real_roots",
                        lambda: [protected_root])
    for root in (protected_root, protected_root / "nested"):
        if not root.exists():
            root.mkdir()
        with pytest.raises(core_boot.BootstrapError) as ei:
            core_boot.bootstrap(root, mode="write", db_path=other_db,
                                ensure_owner=False, command="probe-root")
        assert ei.value.code == "REAL_LIBRARY_REFUSED"
        assert ei.value.status_code == 409
        assert not (protected_root / "data" / ".lithub.lock").exists()
        assert not (root / "data" / ".lithub.lock").exists()
        assert not (protected_root / "config" / "config.local.json").exists()
        assert not (protected_root / "secrets").exists()
        assert not other_db.parent.exists()
        assert core_boot.current_context() is None
