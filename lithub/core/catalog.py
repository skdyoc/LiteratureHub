"""Local library discovery. Never initialise a database or import a library's plugins."""
from __future__ import annotations

import json
import os
import stat
import sqlite3
from collections import deque
from datetime import datetime
from pathlib import Path

from . import libraries
from ..config import Config
from ..db import Database, _is_network_path

# Keep enumeration out of browser profiles, build trees and attachment trees.
_SKIP = {"windows", "programdata", "program files", "program files (x86)", "users",
         "system volume information", "appdata", "node_modules", "venv", "site-packages",
         "__pycache__", "temp", "tmp", "build", "dist", "secrets", "backups", "data",
         "profiles", "extensions", "cdp_profile2", "cache", "recovery"}
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_OFFLINE = getattr(stat, "FILE_ATTRIBUTE_OFFLINE", 0x1000)


def _metadata(path):
    try:
        if path.stat().st_size <= 65536:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def note_opened(root):
    """One file per library. A scan or a request to switch never counts as a visit."""
    root = Path(root).resolve()
    entry = {"root": str(root), "opened": datetime.now().astimezone().isoformat(timespec="seconds")}
    libraries._write(libraries.home() / "recent" / (libraries.path_key(root) + ".json"), entry)


def _local(path):
    if not path.is_absolute() or str(path).startswith("\\\\"):
        return False
    if os.name == "nt":
        import ctypes
        return ctypes.windll.kernel32.GetDriveTypeW(path.anchor) == 3
    return True


def _plain(path):
    try:
        info = path.lstat()
        return not (stat.S_ISLNK(info.st_mode) or
                    getattr(info, "st_file_attributes", 0) & (_REPARSE | _OFFLINE))
    except OSError:
        return False


def _history():
    records = {}
    try:
        for path in (libraries.home() / "recent").glob("*.json"):
            data = _metadata(path)
            try:
                root = Path(data["root"])
                stamp = datetime.fromisoformat(data["opened"])
                if stamp.tzinfo and _local(root):
                    records[root] = stamp
            except (KeyError, TypeError, ValueError, OSError):
                continue
    except OSError:
        pass
    return records


def locations():
    """Common folders first, then a bounded search on fixed drives only."""
    yield libraries.home() / "Libraries", 2
    home = Path.home()
    for folder in ("Documents", "Desktop", "Downloads"):
        yield home / folder, 3
    yield home, 2
    if os.name == "nt":
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if mask & (1 << i):
                root = Path(chr(65 + i) + ":/")
                if _local(root):
                    yield root, 4


def _candidates(seeds, stopped):
    # Depth is per seed so a shallow pass never hides a deeper explicit search.
    queue = deque(seeds)
    seen = {}
    remaining = 12000
    while queue and remaining and not stopped():
        root, depth = queue.popleft()
        if seen.get(root, -1) >= depth or not _local(root):
            continue
        seen[root] = depth
        remaining -= 1
        try:
            if not _plain(root) or (root / ".lithub-ignore").exists():
                continue
            if (root / "data").is_dir() and _plain(root / "data"):
                yield root
                if (root / "library.json").is_file():
                    continue
            if not depth:
                continue
            with os.scandir(root) as items:
                for item in items:
                    if stopped():
                        return
                    name = item.name.casefold()
                    if name.startswith((".", "$")) or name in _SKIP:
                        continue
                    if item.is_dir(follow_symlinks=False) and len(queue) < 12000:
                        pair = (Path(item.path), depth - 1)
                        if "literaturehub" in name or name.startswith("library"):
                            queue.appendleft(pair)
                        else:
                            queue.append(pair)
        except (OSError, ValueError):
            continue


def _describe(root, opened, selected):
    # Consult the same config as startup, but never follow a discovered root to an
    # unrelated database. Custom external paths can still be opened manually.
    marker = root / "library.json"
    if marker.exists() and not _plain(marker):
        return
    if not (marker.is_file() or (root / "config" / "config.local.json").is_file()
            or (root / "data" / "library.db").is_file()):
        return
    path = Config.load(root, write_local=False).db_path()
    if (not _local(path) or path.parent != root / "data" or not _plain(path)
            or not path.is_file() or not path.stat().st_size):
        return
    if any(p.exists() and not _plain(p) for p in
           (Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal"))):
        return
    db = Database.open_read(path, root=root)
    try:
        conn = db._conn
        cols = {row[1] for row in conn.execute("PRAGMA table_info(papers)")}
        if not {"id", "title"} <= cols or not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='papers'").fetchone():
            return
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='files'").fetchone():
            return
        count = conn.execute("SELECT count(*) FROM papers").fetchone()[0]
        legacy = not db.is_v2
    finally:
        db.close()
    name = _metadata(marker).get("name")
    if not isinstance(name, str) or not name.strip():
        name = root.name
    return {"root": str(root), "name": name.strip()[:100], "papers": count, "legacy": legacy,
            "selected": root == selected, "last_opened": opened.isoformat() if opened else None,
            "modified": datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")}


def discover(*, seeds=None, stopped=lambda: False, on_found=None):
    """Pass seeds for a scoped search without consulting global visit history."""
    public = seeds is None
    selected = libraries.selected() if public else None
    history = _history() if public else {}
    if public:
        seeds = ([(selected, 0)] if selected else []) + [(root, 0) for root in history]
        if selected:
            seeds.append((selected.parent, 1))
        seeds.extend(locations())
    results = {}
    for candidate in _candidates(seeds, stopped):
        try:
            root = candidate.resolve()
            if root in results or not _local(root) or _is_network_path(root):
                continue
            row = _describe(root, history.get(root), selected)
        except (OSError, ValueError, TypeError, RuntimeError, OverflowError, AttributeError, sqlite3.Error):
            continue
        if row:
            results[root] = row
            if on_found is not None:
                on_found(row)
    return sorted(results.values(), key=sort_key)


def sort_key(row):
    visit = row["last_opened"]
    stamp = datetime.fromisoformat(visit or row["modified"]).timestamp()
    return not row["selected"], not bool(visit), row["legacy"], -stamp, row["root"].casefold()
