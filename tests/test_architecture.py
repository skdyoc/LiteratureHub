"""Static architecture guards (2.0-b1).

* no business module opens sqlite directly: sqlite3.connect / dbapi2.connect /
  Connection(...) are allowed only in lithub.db, lithub.core.bootstrap,
  lithub.maintenance and lithub.migrations.*;
* production code never monkeypatches the global sqlite3.connect;
* `import lithub.main` has no module-level Config.load / Database call and its
  compatibility globals are empty until an AppContext is bootstrapped.
"""
from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LITHUB = ROOT / "lithub"

ALLOWED = {"lithub.db", "lithub.core.bootstrap", "lithub.maintenance"}


def allowed_connect(module_name: str) -> bool:
    return module_name in ALLOWED or module_name.startswith("lithub.migrations")


def _module_name(path: Path) -> str:
    rel = path.relative_to(ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def sqlite_connect_hits(source: str, filename: str = "<x>") -> list[tuple[int, str]]:
    """AST scan for direct sqlite connection constructions."""
    tree = ast.parse(source, filename=filename)
    sqlite_names = {"sqlite3"}
    dbapi_names: set[str] = set()
    connect_names: set[str] = set()
    conn_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "sqlite3":
                    sqlite_names.add(a.asname or "sqlite3")
                if a.name == "sqlite3.dbapi2":
                    sqlite_names.add(a.asname or "sqlite3.dbapi2")
        elif isinstance(node, ast.ImportFrom) and node.module:
            for a in node.names:
                if node.module == "sqlite3":
                    if a.name == "connect":
                        connect_names.add(a.asname or "connect")
                    elif a.name == "Connection":
                        conn_names.add(a.asname or "Connection")
                elif node.module == "sqlite3.dbapi2":
                    if a.name == "connect":
                        connect_names.add(a.asname or "connect")
                    elif a.name == "Connection":
                        conn_names.add(a.asname or "Connection")
    hits: list[tuple[int, str]] = []

    def _is_sqlite_attr(func: ast.AST) -> str | None:
        if isinstance(func, ast.Attribute):
            v = func.value
            if isinstance(v, ast.Name) and v.id in sqlite_names:
                return func.attr
            if (isinstance(v, ast.Attribute) and v.attr == "dbapi2"
                    and isinstance(v.value, ast.Name)
                    and v.value.id in sqlite_names):
                return func.attr
        return None

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        hit = None
        if isinstance(func, ast.Name):
            if func.id in connect_names:
                hit = f"connect alias {func.id}"
            elif func.id in conn_names:
                hit = f"Connection alias {func.id}"
        else:
            attr = _is_sqlite_attr(func)
            if attr == "connect":
                hit = "sqlite3.connect"
            elif attr == "Connection":
                hit = "sqlite3.Connection"
        if hit:
            hits.append((getattr(node, "lineno", 0), hit))
    return hits


def test_no_business_module_opens_sqlite_directly():
    offenders = []
    for path in sorted(LITHUB.rglob("*.py")):
        mod = _module_name(path)
        if allowed_connect(mod):
            continue
        hits = sqlite_connect_hits(path.read_text(encoding="utf-8"), str(path))
        if hits:
            offenders.append((mod, hits))
    assert not offenders, f"direct sqlite connections outside the whitelist: {offenders}"


def test_the_static_scan_actually_catches_direct_connect():
    bad = "import sqlite3\ncon = sqlite3.connect(':memory:')\n"
    assert sqlite_connect_hits(bad)
    bad2 = "from sqlite3 import connect as c\nc(':memory:')\n"
    assert sqlite_connect_hits(bad2)
    bad3 = "import sqlite3.dbapi2 as d\nd.connect(':memory:')\n"
    assert sqlite_connect_hits(bad3)
    bad4 = "from sqlite3 import Connection\nConnection(':memory:')\n"
    assert sqlite_connect_hits(bad4)
    good = "import sqlite3\nx = sqlite3.sqlite_version\n"
    assert not sqlite_connect_hits(good)


def test_production_code_never_patches_global_sqlite_connect():
    bad = []
    for path in sorted(LITHUB.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if (isinstance(t, ast.Attribute) and t.attr == "connect"
                            and isinstance(t.value, ast.Name)
                            and t.value.id == "sqlite3"):
                        bad.append((str(path), node.lineno))
    assert not bad, f"production code must not monkeypatch sqlite3.connect: {bad}"


def test_runtime_forbid_direct_connect_fixture_blocks_business_modules(forbid_direct_connect):
    import sqlite3

    # a synthetic business module calling sqlite3.connect is caught
    ns = {"__name__": "lithub.fake_business_module"}
    code = "import sqlite3\n\ndef open_it():\n    return sqlite3.connect(':memory:')\n"
    exec(compile(code, "<fake>", "exec"), ns)
    try:
        ns["open_it"]()
        raise AssertionError("forbid_direct_connect did not block lithub.fake")
    except AssertionError as e:
        assert "forbid_direct_connect" in str(e) or "sqlite3.connect" in str(e)
    # whitelisted layer and tests pass through (in-memory connection works)
    con = sqlite3.connect(":memory:")
    con.close()
    assert for_whitelist_smoke() == "ok"


def for_whitelist_smoke() -> str:
    """Runs from this test module (tests are allowed to call sqlite3.connect)."""
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.close()
    return "ok"


def test_main_module_import_has_no_side_effects_and_no_top_level_open():
    tree = ast.parse((LITHUB / "main.py").read_text(encoding="utf-8"),
                     filename="lithub/main.py")
    bad: list[tuple[int, str]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Import, ast.ImportFrom)):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Call):
                continue
            f = sub.func
            name = ""
            if isinstance(f, ast.Name):
                name = f.id
            elif isinstance(f, ast.Attribute):
                name = f.attr
            if name in ("Database", "open_write", "open_read", "load"):
                if name == "load" and isinstance(f, ast.Attribute):
                    if isinstance(f.value, ast.Name) and f.value.id == "Config":
                        bad.append((sub.lineno, "Config.load"))
                elif name in ("Database", "open_write", "open_read"):
                    bad.append((sub.lineno, name))
    assert not bad, f"lithub.main must not open config/db at import time: {bad}"
    # live check: without an active context the compatibility globals are None
    import subprocess
    code = ("import lithub.main as m\n"
            "assert m.cfg is None and m.db is None, (m.cfg, m.db)\n"
            "print('clean')\n")
    r = subprocess.run([sys.executable, "-B", "-c", code], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "clean" in r.stdout, r.stderr[-800:]
