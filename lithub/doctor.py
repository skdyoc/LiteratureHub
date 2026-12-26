"""Read-only environment / library diagnostics for `lithub doctor`.

Never writes to the data root: it binds a socket only to test the configured
port, opens the database through ``bootstrap(mode="read")`` (mode=ro +
query_only, sidecar-safe), reads at most the config file and makes no network
requests (no proxy probe, no mihomo, no Chrome, no secrets content).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _parse_integrity_check(rows) -> tuple[list[str], list[str], list[str]]:
    """Split SQLite PRAGMA integrity_check output into lines.

    SQLite 3.40 returns one string containing embedded newlines and an
    informational ``*** in database main ***`` header when it reports pages
    that are never used.  Those known page warnings are non-fatal per M0;
    only genuine errors (and the header itself is not an error) are fatal.
    Returns ``(fatal, page_warnings, all_lines)``.
    """
    lines: list[str] = []
    for row in rows:
        if isinstance(row, str):
            value = row
        else:
            try:
                value = row[0]
            except Exception:
                value = row
        lines.extend(str(value).splitlines())
    lines = [ln.strip() for ln in lines if ln.strip()]
    page_warn = [ln for ln in lines
                 if re.match(r"^Page \d+ is never used$", ln)]
    header_re = re.compile(r"^\*\*\* in database .+ \*\*\*$")
    fatal = [ln for ln in lines
             if ln.lower() != "ok" and ln not in page_warn
             and not header_re.match(ln)]
    return fatal, page_warn, lines


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _heartbeat_age(holder: dict | None) -> float | None:
    if not holder:
        return None
    raw = holder.get("last_heartbeat") or holder.get("started_at")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds()
    except Exception:
        return None


def run_doctor(root: Path | str, *, full: bool = False,
               allow_real_data: bool = False) -> dict[str, Any]:
    from . import __version__
    from . import config as config_mod
    from . import versions

    root_p = Path(root).resolve()
    checks: list[dict[str, Any]] = []

    def add(cid: str, title: str, status: str, detail: str = "",
            data: Any = None, blocking: bool = True) -> dict:
        item = {"id": cid, "title": title, "status": status,
                "blocking": bool(blocking), "detail": detail, "data": data}
        checks.append(item)
        return item

    def ok(cid, title, detail="", data=None):
        return add(cid, title, "ok", detail, data)

    def warn(cid, title, detail="", data=None):
        return add(cid, title, "warn", detail, data, blocking=False)

    def fail(cid, title, detail="", data=None):
        return add(cid, title, "fail", detail, data)

    def skip(cid, title, detail="", data=None):
        return add(cid, title, "skip", detail, data, blocking=False)

    info = versions.version_info()

    # ---- version --------------------------------------------------------
    v_ok = (str(info["product"]) == str(__version__)
            and str(info["schema"]) == "2"
            and str(info["config"]) == str(config_mod.CONFIG_SCHEMA_VERSION)
            and str(info["api"]) == "1" and str(info["protocol"]) == "1")
    add("version", "版本", "ok" if v_ok else "fail",
        f"product {info['product']} / api {info['api']} / schema {info['schema']} "
        f"/ config {info['config']} / protocol {info['protocol']}",
        {"version": info, "package": __version__, "frozen": config_mod.frozen()})

    # ---- data_root ------------------------------------------------------
    if not root_p.exists():
        fail("data_root", "数据根", f"数据根不存在: {root_p}",
             {"path": str(root_p)})
    elif not root_p.is_dir():
        fail("data_root", "数据根", f"数据根不是目录: {root_p}",
             {"path": str(root_p)})
    elif not os.access(root_p, os.W_OK):
        fail("data_root", "数据根", f"数据根不可写: {root_p}",
             {"path": str(root_p)})
    else:
        ok("data_root", "数据根", f"{root_p} (可写)",
           {"path": str(root_p), "frozen": config_mod.frozen()})

    # ---- config ---------------------------------------------------------
    from .core.libraries import profile
    local_path = profile(root_p) / "config" / "config.local.json"
    cfg = None
    if not local_path.is_file():
        warn("config", "配置", f"尚未生成 {local_path}（首次启动将从模板创建或使用默认值）",
             {"path": str(local_path)})
        try:
            cfg = config_mod.Config.load(root_p, write_local=False)
        except Exception:
            cfg = None
    else:
        try:
            raw = json.loads(local_path.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError("config.local.json 不是 JSON 对象")
            cfg = config_mod.Config.load(root_p, write_local=False)
            host = cfg.get("app.host", "127.0.0.1")
            port = cfg.get("app.port", 8765)
            if not isinstance(host, str) or not str(host).strip():
                raise ValueError("app.host 不是非空文本")
            if isinstance(port, bool) or not isinstance(port, int) or not (
                    1 <= port <= 65535):
                raise ValueError(f"app.port 不是 1..65535 的整数: {port!r}")
            ok("config", "配置", f"{local_path} (JSON 合法)",
               {"path": str(local_path), "host": host, "port": port,
                "database_path": str(cfg.db_path())})
        except Exception as e:
            fail("config", "配置", f"{local_path}: {type(e).__name__}: {e}",
                 {"path": str(local_path)})
            try:
                cfg = config_mod.Config(config_mod._deep_merge(
                    config_mod.DEFAULTS, {}), root_p)
            except Exception:
                cfg = None

    if cfg is None:
        from .config import Config, DEFAULTS
        cfg = Config(config_mod._deep_merge(DEFAULTS, {}), root_p)

    # ---- database + read-only context ----------------------------------
    ctx = None
    try:
        from .core.bootstrap import bootstrap as core_bootstrap
        ctx = core_bootstrap(root_p, mode="read", command="doctor",
                             activate=False)
    except Exception as e:
        ctx = None
        db_boot_error = f"{type(e).__name__}: {e}"
    else:
        db_boot_error = ""

    db_path = Path(ctx.db_path) if ctx is not None else Path(cfg.db_path())
    db = ctx.db if ctx is not None else None
    is_v2 = False
    schema_status = "skip"
    try:
        if ctx is None and db_boot_error:
            fail("database", "数据库", f"只读打开失败: {db_boot_error}",
                 {"path": str(db_path)})
        elif db is None or not db_path.is_file():
            skip("database", "数据库", f"尚未初始化: {db_path} 不存在",
                 {"path": str(db_path), "exists": False})
        else:
            conn = db._conn
            size = db_path.stat().st_size
            try:
                from .db import sqlite_selftest
                sqlite_ver = sqlite_selftest()
            except Exception as e:
                sqlite_ver = f"sqlite selftest failed: {e}"
            is_v2 = bool(db.is_v2)
            ok("database", "数据库", f"{db_path} ({size} bytes, v2={is_v2})",
               {"path": str(db_path), "size": size, "is_v2": is_v2,
                "sqlite": sqlite_ver})
    finally:
        pass

    conn = db._conn if db is not None else None
    if conn is not None and db_path.is_file():
        # ---- schema -----------------------------------------------------
        try:
            sv_row = conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'").fetchone()
            sv = int(sv_row[0]) if sv_row else 0
            objs = {str(r[0]): str(r[1]) for r in conn.execute(
                "SELECT name, type FROM sqlite_master WHERE type IN ('table','view')")}
            if sv == 2 and is_v2:
                required = ("assets", "asset_origins", "paper_assets",
                            "asset_components", "asset_operations",
                            "asset_index_state", "paper_index_status",
                            "schema_migrations", "files_legacy", "api_clients",
                            "tasks", "task_items", "task_events",
                            "task_artifacts", "tool_requests",
                            "tool_invocations")
                missing = [t for t in required if objs.get(t) != "table"]
                missing += [t for t in ("files",) if objs.get(t) != "view"]
                missing_trig = [t for t in ("files_readonly_insert",
                                            "files_readonly_update",
                                            "files_readonly_delete",
                                            "tool_invocations_no_update",
                                            "tool_invocations_no_delete")
                                if conn.execute(
                                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                                    "AND name=?", (t,)).fetchone() is None]
                if missing or missing_trig:
                    fail("schema", "Schema",
                         "schema v2 缺少对象: " + ", ".join(missing + missing_trig),
                         {"schema_version": sv, "missing": missing,
                          "missing_triggers": missing_trig})
                else:
                    ok("schema", "Schema", "schema v2 对象齐全",
                       {"schema_version": sv})
            elif sv == 1:
                warn("schema", "Schema",
                     "schema v1（旧版）: 需在人工确认后运行 `lithub migrate --check` / `--apply`",
                     {"schema_version": sv})
            else:
                fail("schema", "Schema", f"schema_version={sv} 不受支持或对象不匹配",
                     {"schema_version": sv})
        except Exception as e:
            fail("schema", "Schema", f"{type(e).__name__}: {e}")

        # ---- db_integrity ----------------------------------------------
        try:
            rows = list(conn.execute("PRAGMA integrity_check"))
            fatal, page_warn, lines = _parse_integrity_check(rows)
            fk = [tuple(r) for r in conn.execute("PRAGMA foreign_key_check")]
            data = {"integrity": lines[:20], "page_warnings": page_warn[:20],
                    "foreign_key_errors": len(fk)}
            if fatal or fk:
                fail("db_integrity", "数据库完整性",
                     f"integrity/fk 失败: fatal={fatal[:3]} fk={len(fk)}", data)
            elif page_warn:
                warn("db_integrity", "数据库完整性",
                     "integrity_check ok（仅有既有的 Page never used 告警）: "
                     + ", ".join(page_warn[:5]), data)
            else:
                ok("db_integrity", "数据库完整性", "integrity_check ok, foreign_key ok",
                   data)
        except Exception as e:
            fail("db_integrity", "数据库完整性", f"{type(e).__name__}: {e}")

        # ---- fts --------------------------------------------------------
        try:
            papers_n = int(conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0])
            counts = {}
            errs = []
            for table in ("papers_fts", "papers_fts3"):
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                    (table,)).fetchone()
                if not exists:
                    errs.append(f"{table} missing")
                    continue
                n = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                distinct = int(conn.execute(
                    f"SELECT COUNT(DISTINCT papers_id) FROM {table}").fetchone()[0])
                orphans = int(conn.execute(
                    f"SELECT COUNT(DISTINCT papers_id) FROM {table} WHERE "
                    "papers_id NOT IN (SELECT id FROM papers)").fetchone()[0])
                counts[table] = {"rows": n, "distinct_papers": distinct,
                                 "orphans": orphans}
                if orphans:
                    errs.append(f"{table} 有 {orphans} 篇孤儿索引")
                if distinct != papers_n:
                    errs.append(f"{table} 覆盖 {distinct} != papers {papers_n}")
            if errs:
                fail("fts", "全文索引", "; ".join(errs),
                     {"papers": papers_n, **counts})
            else:
                ok("fts", "全文索引", f"papers_fts/papers_fts3 与 papers({papers_n}) 一致",
                   {"papers": papers_n, **counts})
        except Exception as e:
            fail("fts", "全文索引", f"{type(e).__name__}: {e}")

        # ---- assets -----------------------------------------------------
        if not is_v2:
            skip("assets", "资产", "非 schema v2，跳过资产校验")
        else:
            try:
                n_assets = int(conn.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
                n_links = int(conn.execute(
                    "SELECT COUNT(*) FROM paper_assets WHERE status<>'superseded'"
                ).fetchone()[0])
                missing_status = int(conn.execute(
                    "SELECT COUNT(*) FROM assets WHERE status='missing'").fetchone()[0])
                dangling_links = int(conn.execute(
                    "SELECT COUNT(*) FROM paper_assets pa LEFT JOIN assets a "
                    "ON a.asset_id=pa.asset_id WHERE a.asset_id IS NULL"
                ).fetchone()[0])
                bad_index = int(conn.execute(
                    "SELECT COUNT(*) FROM asset_index_state ais JOIN assets a "
                    "ON a.asset_id=ais.asset_id WHERE ais.state='indexed' AND "
                    "(ais.indexed_sha256 IS NULL OR ais.indexed_sha256<>a.sha256)"
                ).fetchone()[0])
                data: dict[str, Any] = {
                    "assets": n_assets, "active_links": n_links,
                    "missing_status": missing_status,
                    "dangling_links": dangling_links,
                    "bad_index_state": bad_index,
                }
                errs = []
                if missing_status:
                    errs.append(f"{missing_status} 个资产标为 missing")
                if dangling_links:
                    errs.append(f"{dangling_links} 条链接指向不存在的资产")
                if bad_index:
                    errs.append(f"{bad_index} 条 asset_index_state 与 sha 不一致")
                if full:
                    from .maintenance import verify_library
                    rep = verify_library(db_path, root=root_p, cfg=cfg,
                                         mode="full", include_unreferenced=False,
                                         allow_real_data=allow_real_data)
                    data["full_verify"] = {
                        "ok": rep.get("ok"), "status": rep.get("status"),
                        "errors": len(rep.get("errors") or []),
                        "warnings": len(rep.get("warnings") or []),
                    }
                    if rep.get("status") == "refused":
                        errs.append("完整校验被真实库保护闸拒绝（需要 --allow-real-data）")
                    elif not rep.get("ok"):
                        first = (rep.get("errors") or [])
                        msg = ""
                        if first:
                            f0 = first[0]
                            msg = (f0.get("message") if isinstance(f0, dict)
                                   else str(f0))
                        errs.append("完整校验未通过" + (f": {msg[:200]}" if msg else ""))
                if errs:
                    fail("assets", "资产", "; ".join(errs), data)
                else:
                    ok("assets", "资产", f"{n_assets} assets / {n_links} active links"
                       + ("（已做完整哈希校验）" if full else "（快速检查：未哈希文件）"),
                       data)
            except Exception as e:
                fail("assets", "资产", f"{type(e).__name__}: {e}")

        # ---- legacy_view ------------------------------------------------
        if not is_v2:
            skip("legacy_view", "旧 files 视图", "非 schema v2，跳过")
        else:
            try:
                ftype = conn.execute(
                    "SELECT type FROM sqlite_master WHERE name='files'").fetchone()
                ltype = conn.execute(
                    "SELECT type FROM sqlite_master WHERE name='files_legacy'").fetchone()
                trigs = {str(r[0]) for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger' AND "
                    "name LIKE 'files_readonly_%'")}
                want = {"files_readonly_insert", "files_readonly_update",
                        "files_readonly_delete"}
                problems = []
                if not ftype or ftype[0] != "view":
                    problems.append("files 不是 view")
                if not ltype or ltype[0] != "table":
                    problems.append("files_legacy 不是 table")
                if not want <= trigs:
                    problems.append("缺少只读触发器: " + ", ".join(sorted(want - trigs)))
                if problems:
                    fail("legacy_view", "旧 files 视图", "; ".join(problems))
                else:
                    ok("legacy_view", "旧 files 视图",
                       "files 是只读 view + 3 个只读触发器齐全")
            except Exception as e:
                fail("legacy_view", "旧 files 视图", f"{type(e).__name__}: {e}")

        # ---- owner_credential -------------------------------------------
        try:
            from .auth import owner as owner_mod
            st = owner_mod.inspect_owner_credentials(cfg, db, root=root_p)
            s = st.get("status")
            if s == "ready":
                ok("owner_credential", "owner 凭据", "DPAPI 凭据文件与数据库一致",
                   {"path": st.get("path")})
            elif s == "not_initialized":
                skip("owner_credential", "owner 凭据",
                     "尚未初始化（首次写模式启动时创建）", {"path": st.get("path")})
            else:
                fail("owner_credential", "owner 凭据",
                     st.get("message") or f"status={s}",
                     {"path": st.get("path"), "status": s})
        except Exception as e:
            fail("owner_credential", "owner 凭据", f"{type(e).__name__}: {e}")

    else:
        for cid, title in (("schema", "Schema"),
                           ("db_integrity", "数据库完整性"),
                           ("fts", "全文索引"),
                           ("assets", "资产"), ("legacy_view", "旧 files 视图"),
                           ("owner_credential", "owner 凭据")):
            skip(cid, title, "数据库不可用/尚未初始化")

    # ---- qt -------------------------------------------------------------
    try:
        from .app import qtsetup
        qtsetup.ensure()
        import PySide6
        ok("qt", "Qt / PySide6",
           f"PySide6 {PySide6.__version__} / Qt {PySide6.QtCore.qVersion()}",
           {"pyside6": PySide6.__version__, "qt": PySide6.QtCore.qVersion()})
    except Exception as e:
        fail("qt", "Qt / PySide6", f"{type(e).__name__}: {e}")

    # ---- port -----------------------------------------------------------
    host = str(cfg.get("app.host", "127.0.0.1"))
    try:
        port = int(cfg.get("app.port", 8765) or 8765)
    except Exception:
        port = 8765
    try:
        with socket.socket() as s:
            s.bind((host, port))
        ok("port", "端口", f"{host}:{port} 空闲",
           {"host": host, "port": port, "free": True})
    except OSError:
        from .desktop import alive
        running = alive(f"http://{host}:{port}")
        if running:
            ok("port", "端口", f"{host}:{port} 由运行中的 LiteratureHub 占用",
               {"host": host, "port": port, "free": False, "literaturehub": True})
        else:
            fail("port", "端口", f"{host}:{port} 被其他程序占用",
                 {"host": host, "port": port, "free": False,
                  "literaturehub": False})

    # ---- proxy ----------------------------------------------------------
    try:
        from .connectors import proxy as proxy_mod
        proxy_url = cfg.get("connectors.cdp.proxy")
        domains = cfg.get("connectors.cdp.proxy_domains") or []
        autostart = cfg.get("connectors.cdp.proxy_autostart")
        env_present = [v for v in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                                   "http_proxy", "https_proxy", "all_proxy")
                       if os.environ.get(v)]
        pac = proxy_mod.pac_text(cfg)
        pac_url = proxy_mod.pac_url(cfg)
        pdata = {"proxy": proxy_url, "proxy_domains": domains,
                 "autostart": autostart is not None,
                 "pac_url": pac_url, "env_proxy_vars": env_present,
                 "pac_has_find": "FindProxyForURL" in (pac or "")}
        problems = []
        warns = []
        if "FindProxyForURL" not in (pac or ""):
            problems.append("PAC 文本无效")
        if isinstance(autostart, dict):
            exe = autostart.get("exe")
            if exe:
                ep = Path(str(exe))
                if not ep.is_absolute():
                    ep = root_p / ep
                if not ep.is_file():
                    warns.append(f"proxy_autostart.exe 不存在: {exe}")
        if problems:
            fail("proxy", "代理 / PAC", "; ".join(problems), pdata)
        elif warns:
            warn("proxy", "代理 / PAC", "; ".join(warns)
                 + "（只查配置，不探测网络、不启动代理）", pdata)
        else:
            ok("proxy", "代理 / PAC",
               ("已配置代理" if proxy_url else "未配置代理（直连）")
               + "；PAC 可生成（只读检查，不探测网络、不启动代理）", pdata)
    except Exception as e:
        fail("proxy", "代理 / PAC", f"{type(e).__name__}: {e}")

    # ---- permissions ----------------------------------------------------
    def _can_write(path: Path) -> bool:
        p = path
        while not p.exists() and p != p.parent:
            p = p.parent
        if p.exists() and not p.is_dir():
            p = p.parent
        return os.access(str(p), os.W_OK)

    targets = [
        ("data_root", root_p),
        ("config_dir", profile(root_p) / "config"),
        ("config_file", local_path),
        ("data_dir", root_p / "data"),
        ("db_parent", db_path.parent),
        ("backups_dir", root_p / "data" / "backups"),
        ("managed_library", root_p / "data" / "library"),
        ("managed_mineru", root_p / "data" / "mineru"),
        ("secrets_dir", root_p / "secrets"),
    ]
    perm = {}
    bad = []
    for name, target in targets:
        exists = target.exists()
        writable = _can_write(target) if name != "config_file" else (
            os.access(str(target), os.W_OK) if target.exists()
            else _can_write(target.parent))
        readable = os.access(str(target if exists else target.parent), os.R_OK)
        perm[name] = {"path": str(target), "exists": exists,
                      "writable": bool(writable), "readable": bool(readable)}
        if name == "config_file":
            if exists and not readable:
                bad.append(name)
            continue
        if exists and not writable:
            bad.append(name)
        if not exists and not writable:
            bad.append(name)
    if bad:
        fail("permissions", "权限", "不可写/不可读: " + ", ".join(bad), perm)
    else:
        ok("permissions", "权限", "数据根/配置/数据目录可读写（未读取 secrets 内容）", perm)

    # ---- disk -----------------------------------------------------------
    try:
        usage = shutil.disk_usage(str(root_p))
        db_size = db_path.stat().st_size if db_path.is_file() else 0
        free = int(usage.free)
        percent_free = round(free * 100.0 / usage.total, 2) if usage.total else 0.0
        ddata = {"total": int(usage.total), "free": free, "used": int(usage.used),
                 "percent_free": percent_free, "db_size": db_size}
        if free < 1 * 1024 ** 3 or percent_free < 5.0:
            warn("disk", "磁盘空间", f"可用 {free / 1e9:.2f} GB ({percent_free}%)",
                 ddata)
        else:
            ok("disk", "磁盘空间",
               f"可用 {free / 1e9:.2f} GB ({percent_free}%)，DB {db_size} bytes",
               ddata)
    except Exception as e:
        warn("disk", "磁盘空间", f"{type(e).__name__}: {e}")

    # ---- lock -----------------------------------------------------------
    try:
        from .core.lock import probe_lock
        probe = probe_lock(root_p)
        h = probe.get("holder")
        ldata = {"path": probe.get("path"), "exists": probe.get("exists"),
                 "held": probe.get("held"), "holder": h,
                 "stale": probe.get("stale"), "corrupt": probe.get("corrupt")}
        if not probe.get("exists"):
            ok("lock", "写锁", "空闲（无锁文件）", ldata)
        elif probe.get("held") is True:
            age = _heartbeat_age(h)
            detail = ("由活进程持有: " + (
                f"pid={h.get('pid')} host={h.get('hostname')} "
                f"started_at={h.get('started_at')} mode={h.get('mode')}"
                if h else "holder JSON 缺失或损坏"))
            if probe.get("corrupt") or h is None:
                fail("lock", "写锁", "OS 锁被活进程持有，但 holder JSON 损坏/缺失", ldata)
            elif age is not None and age > 30:
                warn("lock", "写锁", detail + f"（心跳已 {int(age)} 秒未更新）", ldata)
            else:
                ok("lock", "写锁", detail, ldata)
        elif probe.get("held") is False:
            if probe.get("corrupt"):
                warn("lock", "写锁", "OS 锁空闲，但残留锁 JSON 损坏"
                     "（可用 `lithub unlock --force` 清理）", ldata)
            elif probe.get("stale"):
                warn("lock", "写锁", "OS 锁空闲，但残留旧锁 JSON"
                     "（可用 `lithub unlock --force` 清理）", ldata)
            else:
                ok("lock", "写锁", "空闲", ldata)
        else:
            warn("lock", "写锁", probe.get("note") or "无法探测锁状态", ldata)
    except Exception as e:
        fail("lock", "写锁", f"{type(e).__name__}: {e}")

    if ctx is not None:
        try:
            ctx.close()
        except Exception:
            pass

    failed = [c["id"] for c in checks if c["status"] == "fail"]
    warnings = [c["id"] for c in checks if c["status"] == "warn"]
    return {"ok": not failed, "command": "doctor", "version": info,
            "data_root": str(root_p), "generated_at": _now(),
            "checks": checks, "failed": failed, "warnings": warnings}
