"""Library selection and read-only preflight. No GUI or service imports."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path


def home() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    return (Path(base) if base else Path.home() / ".local" / "share") / "LiteratureHub"


def profile(root: Path) -> Path:
    """Old explicit data roots retain their existing credentials and config."""
    root = Path(root).resolve()
    if not (root / "library.json").is_file():
        return root
    return home() / "profiles" / path_key(root)


def path_key(path):
    return hashlib.sha256(str(Path(path).resolve()).casefold().encode("utf-8")).hexdigest()


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w",
                                     encoding="utf-8") as out:
        json.dump(data, out, ensure_ascii=False, indent=2)
    os.replace(out.name, path)


def remember(root):
    _write(home() / "selection.json", {"root": str(Path(root).resolve())})


def forget_selection():
    """Show the library chooser at next launch without altering any library."""
    _write(home() / "selection.json", {})


def selected():
    try:
        data = json.loads((home() / "selection.json").read_text(encoding="utf-8"))
        p = Path(data["root"])
        if not p.is_absolute():
            return None
        return p
    except (OSError, ValueError, KeyError, TypeError):
        return None


def auto_open(root):
    """Only bypass the picker for an accessible, explicitly opted-in library."""
    from ..config import Config
    try:
        if selected() != root or not root.is_dir():
            return False
        cfg = Config.load(root, write_local=False)
        return cfg.get("app.open_last_library", False) is True and cfg.db_path().is_file()
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def prepare(root, *, manage=None, restored=False):
    """Only called after the user explicitly creates/restores a library."""
    root = Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if not restored and any(root.iterdir()):
        raise ValueError("新建库需要空目录，已有文献库请用打开入口。")
    if restored and not (root / "data" / "library.db").is_file():
        raise ValueError("找不到恢复后的文献库")
    if manage not in (None, "copy", "reference"):
        raise ValueError("未知附件管理方式")
    machine = home() / "profiles" / path_key(root)
    # Never reuse an old identity from a different library at this location.
    if machine.exists() and any(machine.iterdir()):
        old = machine.with_name(machine.name + ".previous-" + uuid.uuid4().hex)
        machine.rename(old)
    if restored:
        token = root / "secrets" / "owner_credential.dpapi"
        if token.is_file():
            (machine / "secrets").mkdir(parents=True)
            shutil.move(str(token), str(machine / "secrets" / token.name))
    if manage:
        _write(machine / "config" / "config.local.json", {"app": {"manage_files": manage}})
    _write(root / "library.json", {"format": 1, "library_id": uuid.uuid4().hex,
                                    "name": root.name, "database": "data/library.db"})
    return root


def inspect_library(root, *, integrity=False):
    from ..config import Config
    from ..migrations import check_migration
    from ..db import Database
    root = Path(root).resolve()
    path = Config.load(root, write_local=False).db_path()
    if not path.is_file() or not path.stat().st_size:
        return {"ok": False, "path": str(path), "status": "not_found",
                "errors": ["这里没有已建好的文献库，请检查目录或连接原磁盘。"]}
    report = check_migration(path, root=root, allow_real_data=True)
    report["path"] = str(path)
    if not report["ok"]:
        return report
    db = Database.open_read(path, root=root)
    try:
        c = db._conn
        report.update(papers=c.execute("SELECT count(*) FROM papers").fetchone()[0],
                      files=c.execute("SELECT count(*) FROM files").fetchone()[0])
        if integrity or report.get("needs_migration"):
            problems = [r[0] for r in c.execute("PRAGMA integrity_check") if r[0] != "ok"]
            if c.execute("PRAGMA foreign_key_check").fetchone():
                problems.append("外键检查未通过")
            if problems:
                report.update(ok=False, errors=problems, status="integrity_failed")
    finally:
        db.close()
    return report


def upgrade(root):
    """Explicit user action only. Each migration step produces its own backup."""
    from ..migrations import migrate_database
    from .lock import acquire_write_lease
    from .. import __version__
    root = Path(root).resolve()
    state = inspect_library(root, integrity=True)
    if not state["ok"] or not state.get("needs_migration"):
        return state
    lease = acquire_write_lease(root, Path(state["path"]), app_version=__version__)
    try:
        for _ in range(4):
            result = migrate_database(state["path"], root=root,
                                      backup_dir=root / "backups", allow_real_data=True)
            if not result["ok"]:
                return result
            state = inspect_library(root, integrity=True)
            if not state["ok"] or not state.get("needs_migration"):
                return state
        raise RuntimeError("升级尚未完成，请保留备份并检查迁移报告。")
    finally:
        lease.release()
