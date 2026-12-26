"""CLI (python -m lithub): commands, --json contract, exit codes, dry-run,
lock awareness, client management and service delegation (2.0-b1).
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from conftest import make_paper, open_test_db

REQUIRED_DOCTOR_IDS = {
    "version", "data_root", "config", "database", "schema", "qt", "port",
    "proxy", "permissions", "disk", "db_integrity", "fts", "assets",
    "legacy_view", "owner_credential", "lock",
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_root(tmp_path: Path, name: str = "cliroot", *,
               migrate: bool = True) -> tuple[Path, Path, int]:
    from lithub.migrations import create_v1_database, migrate_database
    root = tmp_path / name
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    if migrate:
        assert migrate_database(db, root=root)["ok"]
    port = _free_port()
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": port}}), encoding="utf-8")
    return root, db, port


def _run(capsys, *args):
    from lithub import cli
    code = cli.main([str(a) for a in args])
    out, err = capsys.readouterr()
    return code, out, err


def test_external_cli_checks_service_identity_and_uses_only_scoped_token(
        capsys, tmp_path, monkeypatch):
    from lithub import cli, desktop
    from lithub.auth import owner

    base = "http://example.invalid:8765"
    seen = []
    monkeypatch.delenv("LITHUB_API_TOKEN", raising=False)
    monkeypatch.delenv("LITHUB_API_URL", raising=False)
    monkeypatch.setattr(owner, "load_owner_credentials", lambda *args: pytest.fail(
        "external mode read local owner credentials"))
    monkeypatch.setattr(cli, "_http", lambda *args: seen.append(args) or (401, {}))
    args = ("--api-url", base, "--data-root", tmp_path, "task", "show", "9")

    code, doc, _ = _run_json(capsys, *args)
    assert code == cli.EXIT_REFUSED
    assert doc["error"]["code"] == "EXTERNAL_TOKEN_REQUIRED"
    monkeypatch.setattr(desktop, "_service_identity_matches", lambda *args: False)
    code, doc, _ = _run_json(capsys, "--api-token", "external-test", *args)
    assert code == cli.EXIT_REFUSED
    assert doc["error"]["code"] == "SERVICE_IDENTITY_MISMATCH"
    assert seen == []

    def same_service(url, root):
        assert (url, root) == (base, tmp_path)
        return True

    monkeypatch.setattr(desktop, "_service_identity_matches", same_service)
    code, doc, _ = _run_json(capsys, "--api-token", "external-test", *args)
    assert code == cli.EXIT_REFUSED
    assert doc["error"]["code"] == "HTTP_401"
    assert seen == [("GET", f"{base}/api/v1/tasks/9", "external-test")]
    assert cli._external_api.get() is None


def test_cli_bearer_transport_disables_redirects(monkeypatch):
    from lithub import cli

    def opener(proxy_handler, redirect_handler):
        assert proxy_handler.proxies == {}
        assert redirect_handler.redirect_request(None, None, 307, "", {}, "") is None

        class Opener:
            def open(self, request, timeout):
                import io
                import urllib.error

                assert request.get_header("Authorization") == "Bearer external-test"
                raise urllib.error.HTTPError(
                    request.full_url, 302, "Found", {"Location": "http://other.invalid/"},
                    io.BytesIO(b""))

        return Opener()

    monkeypatch.setattr(cli.urllib.request, "build_opener", opener)
    assert cli._http("GET", "http://example.invalid", "external-test") == (302, None)


def _run_json(capsys, *args):
    code, out, err = _run(capsys, *args, "--json")
    text = out.strip()
    assert text, f"expected one JSON document on stdout; stderr={err}"
    doc = json.loads(text)          # exactly one JSON value, nothing else
    assert isinstance(doc, dict)
    return code, doc, err


def _snapshot(root: Path) -> dict[str, tuple[int, str]]:
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[p.relative_to(root).as_posix()] = (
                p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
    return out


# ---------------------------------------------------------------- basic

def test_version_help_and_subprocess_json_stdout(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    code, doc, err = _run_json(capsys, "--data-root", root, "version")
    assert code == 0
    assert set(doc) == {"product", "api", "schema", "config", "protocol"}
    assert doc["product"] and doc["api"] == "1" and doc["schema"] == 2
    assert doc["config"] == 1 and doc["protocol"] == "1"
    # global flag before the subcommand also works
    code, doc2, _ = _run_json(capsys, "--json", "--data-root", root, "version")
    assert code == 0 and doc2 == doc
    # human text + --help
    code, out, _ = _run(capsys, "--data-root", root, "version")
    assert code == 0 and "LiteratureHub" in out and "schema 2" in out
    code, out, _ = _run(capsys, "--help")
    assert code == 0
    for word in ("serve", "desktop", "selftest", "version", "doctor",
                 "search", "paper", "import", "backup", "restore", "verify",
                 "repair", "migrate", "unlock", "client", "exit codes"):
        assert word in out, word
    # real subprocess: stdout is exactly one JSON document
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")}
    env["QT_QPA_PLATFORM"] = "offscreen"
    r = subprocess.run([sys.executable, "-B", "-m", "lithub",
                        "--data-root", str(root), "version", "--json"],
                       capture_output=True, text=True, encoding="utf-8",
                       cwd=str(Path(__file__).resolve().parents[1]),
                       env=env, timeout=120)
    assert r.returncode == 0, r.stderr[-800:]
    assert json.loads(r.stdout) == doc


def test_usage_errors_are_exit_2_and_json_envelope(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate",
                             "--check", "--apply")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, _ = _run_json(capsys, "--data-root", root, "repair",
                             "--apply", "--dry-run")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, _ = _run_json(capsys, "--data-root", root, "no-such-command")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, _ = _run_json(capsys, "--data-root", root, "version",
                             "--verbose", "--quiet")
    assert code == 2 and doc["error"]["code"] == "USAGE"


def test_start_bat_and_packaging_cleanup():
    root = Path(__file__).resolve().parents[1]
    bat = (root / "start.bat").read_bytes()
    assert b"\r\n" in bat
    assert b"\n" not in bat.replace(b"\r\n", b"")       # strictly CRLF
    text = bat.decode("utf-8")
    assert '"%PY%" -m lithub desktop --choose-library %*' in text
    assert "pip install" not in text and "requirements" not in text
    assert "lithub desktop" in text and "browser" not in text
    spec = (root / "packaging" / "LiteratureHub.spec").read_text(encoding="utf-8")
    assert '"web"' not in spec and "(str(ROOT / \"web\")" not in spec
    smoke = (root / "packaging" / "smoke_test.py").read_text(encoding="utf-8")
    assert "/api/v1/health" in smoke and "/api/v1/version" in smoke
    assert "api/v1/import" in smoke and "api/v1/stats" in smoke
    assert not (root / "web").exists()


# ---------------------------------------------------------------- doctor

def test_doctor_json_covers_required_checks_and_is_read_only(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    before = _snapshot(root)
    code, doc, err = _run_json(capsys, "--data-root", root, "doctor")
    assert code == 0, (doc.get("failed"), doc.get("checks"), err)
    assert doc["ok"] is True and doc["command"] == "doctor"
    ids = {c["id"] for c in doc["checks"]}
    assert len(doc["checks"]) == 16 and ids == REQUIRED_DOCTOR_IDS, (
        len(doc["checks"]), REQUIRED_DOCTOR_IDS - ids, ids - REQUIRED_DOCTOR_IDS)
    for c in doc["checks"]:
        assert set(c) >= {"id", "title", "status", "blocking", "detail", "data"}
        assert c["status"] in ("ok", "fail", "warn", "skip")
    # doctor must not write anything (no sidecars, no lock, no config change)
    assert _snapshot(root) == before
    assert not (root / "data" / ".lithub.lock").exists()
    assert not (root / "data" / "library.db-wal").exists()
    # human output
    code, out, _ = _run(capsys, "--data-root", root, "doctor")
    assert code == 0 and "doctor: OK" in out and "owner_credential" in out


def test_doctor_on_uninitialized_root_creates_nothing(capsys, tmp_path):
    root = tmp_path / "fresh"
    (root / "config").mkdir(parents=True)
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": _free_port()}}), encoding="utf-8")
    before = _snapshot(root)
    code, doc, err = _run_json(capsys, "--data-root", root, "doctor")
    assert code == 0, (doc.get("failed"), err)
    byid = {c["id"]: c for c in doc["checks"]}
    ids = [c["id"] for c in doc["checks"]]
    assert len(ids) == 16 and set(ids) == REQUIRED_DOCTOR_IDS, (
        len(ids), REQUIRED_DOCTOR_IDS - set(ids))
    assert byid["database"]["status"] == "skip"
    assert byid["schema"]["status"] == "skip"
    assert byid["db_integrity"]["status"] == "skip"
    assert not (root / "data").exists()
    assert not (root / "secrets").exists()
    assert _snapshot(root) == before


def test_doctor_integrity_parser_splits_multiline_page_warnings():
    from lithub.doctor import _parse_integrity_check
    raw = ("*** in database main ***\n"
           "Page 9789 is never used\n"
           "Page 10415 is never used")
    fatal, page_warn, lines = _parse_integrity_check([raw])
    assert fatal == []
    assert page_warn == ["Page 9789 is never used", "Page 10415 is never used"]
    assert lines[0] == "*** in database main ***"
    fatal2, page2, _ = _parse_integrity_check([
        ("*** in database main ***\n"
         "row 1 missing from index idx\n"
         "Page 9789 is never used",)])
    assert fatal2 == ["row 1 missing from index idx"]
    assert page2 == ["Page 9789 is never used"]
    fatal3, page3, _ = _parse_integrity_check([("ok",)])
    assert fatal3 == [] and page3 == []


# ---------------------------------------------------------------- lock awareness

def test_read_only_commands_work_while_write_lock_held_and_writes_refused(capsys, tmp_path, papers_root):
    from lithub.core import bootstrap as core_boot
    root, db, port = _make_root(tmp_path)
    # import once offline so search/paper have data
    code, doc, err = _run_json(capsys, "--data-root", root, "import",
                               papers_root, "--no-enrich")
    assert code == 0 and doc["ok"] is True and doc["papers_count"] == 3
    code, found, _ = _run_json(capsys, "--data-root", root, "search", "catalyst")
    assert code == 0 and found["total"] >= 1
    pid = found["papers"][0]["id"]
    code, bkdoc, _ = _run_json(capsys, "--data-root", root, "backup",
                               "--label", "before-lock")
    assert code == 0 and bkdoc["ok"] is True
    bk_dir = bkdoc["backup_dir"]

    ctx = core_boot.bootstrap(root, mode="write", command="holder")
    try:
        holder = ctx.lock.holder
        # read-only commands still work
        for args in (("version",),
                     ("doctor",),
                     ("search", "catalyst"),
                     ("paper", str(pid)),
                     ("verify", "--quick"),
                     ("migrate", "--check"),
                     ("client", "list")):
            code, doc, err = _run_json(capsys, "--data-root", root, *args)
            assert code == 0, (args, code, doc, err)
        code, paper_doc, _ = _run_json(capsys, "--data-root", root, "paper", str(pid))
        assert paper_doc["id"] == pid and paper_doc["files"]

        # mutating commands refuse with exit 3 and show the live holder
        db_before = hashlib.sha256(db.read_bytes()).hexdigest()
        for args in (("import", papers_root, "--no-enrich"),
                     ("restore", bk_dir),
                     ("repair", "--apply"),
                     ("migrate", "--apply")):
            code, doc, err = _run_json(capsys, "--data-root", root, *args)
            assert code == 3, (args, code, doc, err)
            assert doc["ok"] is False
            assert doc["error"]["code"] == "LOCK_HELD", (args, doc)
            msg = doc["error"]["message"]
            assert str(holder["pid"]) in msg and holder["hostname"] in msg
            assert holder["started_at"] in msg
        assert hashlib.sha256(db.read_bytes()).hexdigest() == db_before
        # backup (read-only source) is allowed while the writer is running
        code, doc, _ = _run_json(capsys, "--data-root", root, "backup")
        assert code == 0 and doc["ok"] is True
        # unlock --force refuses a live lock
        code, doc, _ = _run_json(capsys, "--data-root", root, "unlock", "--force")
        assert code == 3 and doc["ok"] is False and doc["status"] == "held"
        assert doc["holder"]["boot_id"] == holder["boot_id"]
    finally:
        ctx.close()
    # after release the same mutating commands work again
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "list")
    assert code == 0 and doc["ok"] is True


# ---------------------------------------------------------------- import

def test_import_dry_run_offline_reports_and_not_found(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    papers = tmp_path / "papers-in"
    papers.mkdir()
    make_paper(papers, "2023_Test_catalyst_low_temperature", "# Title\n\nbody catalyst\n")
    before = _snapshot(root)

    code, doc, err = _run_json(capsys, "--data-root", root, "import", papers,
                               "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["ok"] is True
    assert doc["scan_stats"]["plans"] == 1 and len(doc["plans"]) == 1
    assert _snapshot(root) == before            # zero writes, no lock file
    assert not (root / "data" / ".lithub.lock").exists()

    rep_json = tmp_path / "out" / "report.json"
    rep_md = tmp_path / "out" / "report.md"
    code, doc, err = _run_json(capsys, "--data-root", root, "import", papers,
                               "--no-enrich", "--report-json", rep_json,
                               "--report-md", rep_md)
    assert code == 0 and doc["ok"] is True and doc["papers_count"] == 1
    assert rep_json.is_file() and json.loads(rep_json.read_text(encoding="utf-8"))
    assert rep_md.is_file() and "# LiteratureHub import report" in rep_md.read_text(encoding="utf-8")
    # imported into DB and managed copy created (non-destructive copy)
    code, res, _ = _run_json(capsys, "--data-root", root, "search", "catalyst")
    assert code == 0 and res["total"] == 1
    pid = res["papers"][0]["id"]
    code, pdoc, _ = _run_json(capsys, "--data-root", root, "paper", str(pid))
    assert code == 0 and pdoc["id"] == pid
    assert any(f["kind"] == "pdf" for f in pdoc["files"])
    # source tree untouched (non-destructive scan)
    assert (papers / "2023_Test_catalyst_low_temperature" / "paper.pdf").is_file()

    code, doc, err = _run_json(capsys, "--data-root", root, "import",
                               tmp_path / "does-not-exist", "--no-enrich")
    assert code == 5 and doc["error"]["code"] == "NOT_FOUND"


# ---------------------------------------------------------------- maintenance

def test_backup_verify_restore_dry_run_repair_flow(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    before = _snapshot(root)

    code, doc, _ = _run_json(capsys, "--data-root", root, "backup", "--dry-run")
    assert code == 0 and doc["ok"] is True and doc["dry_run"] is True
    assert _snapshot(root) == before

    code, doc, _ = _run_json(capsys, "--data-root", root, "backup", "--label", "t")
    assert code == 0 and doc["ok"] is True and doc["status"] == "completed"
    bk = Path(doc["backup_dir"])
    assert (bk / "manifest.json").is_file() and (bk / "database.db").is_file()

    code, doc, _ = _run_json(capsys, "--data-root", root, "verify", "--backup-dir", bk)
    assert code == 0 and doc["ok"] is True
    code, doc, _ = _run_json(capsys, "--data-root", root, "verify", "--quick")
    assert code == 0 and doc["ok"] is True

    db_sha = hashlib.sha256(db.read_bytes()).hexdigest()
    files_before = len(list((root / "data" / "backups").iterdir()))
    code, doc, _ = _run_json(capsys, "--data-root", root, "restore", bk, "--dry-run")
    assert code == 0 and doc["ok"] is True and doc["dry_run"] is True
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_sha
    assert len(list((root / "data" / "backups").iterdir())) == files_before

    # repair preview writes nothing; --apply backs up first
    code, doc, _ = _run_json(capsys, "--data-root", root, "repair")
    assert code == 0 and doc["ok"] is True and doc["status"] == "dry_run"
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_sha
    assert len(list((root / "data" / "backups").iterdir())) == files_before
    code, doc, _ = _run_json(capsys, "--data-root", root, "repair", "--apply")
    assert code == 0 and doc["ok"] is True and doc["status"] == "completed", doc
    assert doc["backup"]["ok"] is True
    assert len(list((root / "data" / "backups").iterdir())) == files_before + 1


def test_migrate_check_apply_and_dry_run(capsys, tmp_path):
    root, db, port = _make_root(tmp_path, "v1root", migrate=False)
    before = _snapshot(root)
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate", "--check")
    assert code == 1 and doc["status"] == "needs_migration"
    assert doc["needs_migration"] is True and doc["schema_version"] == 1
    assert doc["ok"] is False and doc["error"]["code"] == "MIGRATION_REQUIRED"
    assert _snapshot(root) == before                    # check is read-only
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate", "--apply",
                             "--dry-run")
    assert code == 1 and doc["status"] == "needs_migration" and doc["mode"] == "check"
    assert doc["ok"] is False and doc["error"]["code"] == "MIGRATION_REQUIRED"
    assert _snapshot(root) == before
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate", "--apply")
    assert code == 0 and doc["ok"] is True and doc["status"] == "migrated", doc
    assert Path(doc["backup_path"]).is_file()
    code, doc, _ = _run_json(capsys, "--data-root", root, "migrate", "--check")
    assert code == 0 and doc["status"] == "already_migrated" and doc["ok"] is True
    assert "error" not in doc
    # missing database -> exit 5
    root2, db2, port2 = _make_root(tmp_path, "missingroot", migrate=False)
    db2.unlink()
    code, doc, _ = _run_json(capsys, "--data-root", root2, "migrate", "--check")
    assert code == 5 and doc["status"] == "not_found"


def test_missing_database_repair_and_migrate_apply_exit_5_without_lock(
        capsys, tmp_path):
    root, db, port = _make_root(tmp_path, "missing-ops-root")
    db.unlink()
    before = _snapshot(root)
    for args in (("repair",), ("repair", "--apply"),
                 ("migrate", "--check"), ("migrate", "--apply")):
        code, doc, err = _run_json(capsys, "--data-root", root, *args)
        assert code == 5, (args, code, doc, err)
        assert doc["ok"] is False
        assert doc["error"]["code"] == "DB_NOT_FOUND", (args, doc)
        assert _snapshot(root) == before, args
        assert not (root / "data" / ".lithub.lock").exists(), args


def test_restore_refusals_never_create_or_touch_the_write_lock(
        capsys, tmp_path, monkeypatch):
    from lithub.migrations import v1_to_v2
    src_root, src_db, _ = _make_root(tmp_path, "restore-src")
    code, bkdoc, err = _run_json(capsys, "--data-root", src_root, "backup",
                                 "--label", "for-restore")
    assert code == 0 and bkdoc["ok"] is True, (bkdoc, err)
    bk = Path(bkdoc["backup_dir"])

    root, db, port = _make_root(tmp_path, "restore-guard")
    before = _snapshot(root)
    monkeypatch.setattr(v1_to_v2, "_protected_library_paths", lambda: [db])
    code, doc, err = _run_json(capsys, "--data-root", root, "restore", bk)
    assert code == 4 and doc["error"]["code"] == "REAL_LIBRARY_REFUSED", (doc, err)
    assert _snapshot(root) == before
    assert not (root / "data" / ".lithub.lock").exists()

    empty_bk = tmp_path / "empty-backup"
    empty_bk.mkdir()
    from lithub import maintenance as maintenance_mod
    direct = maintenance_mod.restore_backup(empty_bk, target_db=db, root=root)
    assert direct["ok"] is False
    assert any(e.get("code") == "REAL_LIBRARY_REFUSED"
               for e in direct["errors"]), direct
    code, doc, err = _run_json(capsys, "--data-root", root, "restore", empty_bk)
    assert code == 4 and doc["error"]["code"] == "REAL_LIBRARY_REFUSED", (doc, err)
    assert _snapshot(root) == before
    assert not (root / "data" / ".lithub.lock").exists()

    monkeypatch.setattr(v1_to_v2, "_protected_library_paths", lambda: [])
    code, doc, err = _run_json(capsys, "--data-root", root, "restore", empty_bk)
    assert code == 5 and doc["error"]["code"] == "MANIFEST_MISSING", (doc, err)
    assert _snapshot(root) == before
    assert not (root / "data" / ".lithub.lock").exists()

    code, doc, err = _run_json(capsys, "--data-root", root, "restore", bk,
                               "--backup-parent", bk / "nested")
    assert code == 4 and doc["error"]["code"] == "BACKUP_DIR_READ_ONLY", (doc, err)
    assert _snapshot(root) == before
    assert not (root / "data" / ".lithub.lock").exists()


def test_real_library_guard_refuses_without_allow_flag(capsys, tmp_path, monkeypatch):
    # simulate a protected real library path without ever touching the real data/
    from lithub.migrations import v1_to_v2
    root, db, port = _make_root(tmp_path, "guardroot")
    fake_real = tmp_path / "protected-real.db"
    fake_real.write_bytes(b"")               # must stay untouched (never opened)
    monkeypatch.setattr(v1_to_v2, "_protected_library_paths",
                        lambda: [fake_real])
    cfg_path = root / "config" / "config.local.json"
    cfg_path.write_text(json.dumps({"database": {"path": str(fake_real)},
                                    "app": {"port": port}}), encoding="utf-8")
    backups = root / "data" / "backups"
    n_backups = len(list(backups.iterdir()))
    for args in (("verify", "--quick"), ("backup",),
                 ("migrate", "--check"), ("migrate", "--apply"),
                 ("repair",), ("repair", "--apply")):
        code, doc, _ = _run_json(capsys, "--data-root", root, *args)
        assert code == 4, (args, code, doc)
        assert doc["ok"] is False
        assert (doc["error"]["code"] == "REAL_LIBRARY_REFUSED"
                or doc.get("status") == "refused")
        assert fake_real.stat().st_size == 0
        assert len(list(backups.iterdir())) == n_backups
        assert not (root / "data" / ".lithub.lock").exists()
    assert fake_real.read_bytes() == b""


# ---------------------------------------------------------------- unlock / client / placeholders

def test_unlock_and_placeholder_commands(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    code, doc, _ = _run_json(capsys, "--data-root", root, "unlock")
    assert code == 0 and doc["exists"] is False
    lp = root / "data" / ".lithub.lock"
    lp.write_text(json.dumps({"pid": 999999, "hostname": "old-host",
                              "started_at": "2020-01-01T00:00:00+00:00"}),
                  encoding="utf-8")
    code, doc, _ = _run_json(capsys, "--data-root", root, "unlock")
    assert code == 0 and doc["stale"] is True and doc["held"] is False
    code, doc, _ = _run_json(capsys, "--data-root", root, "unlock", "--force")
    assert code == 0 and doc["status"] == "released" and lp.read_bytes() == b""

    db_before = db.read_bytes()
    # 2.0-b2: acquire/task/tool are real commands (no NOT_IMPLEMENTED placeholder)
    code, doc, _ = _run_json(capsys, "--data-root", root, "acquire")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "list")
    assert code == 0 and doc["ok"] is True and doc["tasks"] == []
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "show", "1")
    assert code == 5 and doc["error"]["code"] == "TASK_NOT_FOUND"
    code, doc, _ = _run_json(capsys, "--data-root", root, "tool", "list")
    assert code == 0 and doc["ok"] is True and doc["count"] == 14
    assert {t["name"] for t in doc["tools"]} >= {
        "search_papers", "get_paper", "get_fulltext", "import_paper",
        "download_pdf", "convert_pdf", "update_metadata", "merge_papers",
        "undo_merge", "create_group", "list_tasks", "get_task",
        "cancel_task", "ask_knowledge_base"}
    code, doc, _ = _run_json(capsys, "--data-root", root, "tool", "schema",
                             "search_papers")
    assert code == 0 and doc["input_schema"]["type"] == "object"
    code, doc, _ = _run_json(capsys, "--data-root", root, "tool", "call", "x")
    assert code == 3 and doc["error"]["code"] == "SERVICE_REQUIRED"
    code, doc, _ = _run_json(capsys, "--data-root", root, "tool", "confirm", "x")
    assert code == 4 and doc["error"]["code"] == "NOT_A_TTY"
    # none of the above touched the write lock or the database
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False
    assert db.read_bytes() == db_before


def test_client_cli_offline_dry_run_lifecycle_and_recover_refusal(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    empty = tmp_path / "no-client-db"
    empty.mkdir()
    code, doc, err = _run_json(capsys, "--data-root", empty, "client", "list",
                               "--dry-run")
    assert code == 5 and doc["error"]["code"] == "NOT_FOUND"
    assert _snapshot(empty) == {}
    before = _snapshot(root)
    # client list is strictly read-only: no lock file, DB rows or secrets
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "list")
    assert code == 0 and doc["ok"] is True and doc["clients"] == []
    assert doc["count"] == 0
    assert _snapshot(root) == before
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "list",
                             "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["clients"] == []
    assert _snapshot(root) == before

    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "create",
                             "--name", "dry", "--scopes", "read", "--dry-run")
    assert code == 0 and doc["dry_run"] is True and doc["would_create"]["scopes"] == ["read"]
    assert _snapshot(root) == before                   # dry-run wrote nothing

    code, doc, err = _run_json(capsys, "--data-root", root, "client", "create",
                               "--name", "bad", "--scopes", "root")
    assert code == 2 and doc["error"]["code"] == "INVALID_SCOPES"

    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "create",
                             "--name", "ext", "--scopes", "read")
    assert code == 0 and doc["ok"] is True
    token = doc["token"]
    cid = doc["client_id"]
    assert token.startswith("lh_") and doc["credential_type"] == "external_client"
    code, listed, _ = _run_json(capsys, "--data-root", root, "client", "list")
    assert token not in json.dumps(listed) and "token_hash" not in json.dumps(listed)
    # owner rows are initialised by the first WRITE bootstrap, not by list
    roles = {c["credential_type"] for c in listed["clients"]}
    assert roles == {"desktop_owner", "cli_owner", "external_client"}
    assert any(c["client_id"] == cid for c in listed["clients"])

    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "rotate", cid)
    assert code == 0 and doc["token"] != token
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "revoke", cid)
    assert code == 0 and doc["revoked_at"]
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "revoke", "nope")
    assert code == 5 and doc["error"]["code"] == "NOT_FOUND"
    # owner rows cannot be rotated through the generic command
    owner_cid = next(c["client_id"] for c in listed["clients"]
                     if c["credential_type"] == "cli_owner")
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "rotate", owner_cid)
    assert code == 4 and doc["error"]["code"] == "owner_credential"

    # recover-owner without a TTY is refused, single JSON doc, file unchanged
    cred_file = root / "secrets" / "owner_credential.dpapi"
    cred_before = cred_file.read_bytes()
    res = subprocess.run(
        [sys.executable, "-B", "-m", "lithub", "--data-root", str(root),
         "client", "recover-owner", "--json"],
        capture_output=True, text=True, encoding="utf-8",
        cwd=str(Path(__file__).resolve().parents[1]),
        env={k: v for k, v in os.environ.items()
             if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")},
        timeout=120)
    assert res.returncode == 4, (res.stdout, res.stderr)
    doc = json.loads(res.stdout)
    assert doc["ok"] is False and doc["reason"] == "not_a_tty"
    assert doc["error"]["code"] == "NOT_A_TTY"
    assert cred_file.read_bytes() == cred_before


def test_offline_client_writes_respect_real_library_guard(capsys, tmp_path,
                                                          monkeypatch):
    from lithub.core import bootstrap as core_boot
    root, db, port = _make_root(tmp_path, "protected-client")
    monkeypatch.setattr(core_boot, "_protected_real_roots", lambda: [root])
    before = _snapshot(root)
    code, doc, err = _run_json(capsys, "--data-root", root, "client", "create",
                               "--name", "must-refuse")
    assert code == 4, (doc, err)
    assert doc["ok"] is False
    assert doc["error"]["code"] == "REAL_LIBRARY_REFUSED"
    assert _snapshot(root) == before           # no lock/db/secret written
    # reading list remains allowed and still writes nothing
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "list")
    assert code == 0 and doc["clients"] == []
    assert _snapshot(root) == before
    # explicit opt-in is required for real-data writes
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "create",
                             "--name", "explicit", "--allow-real-data")
    assert code == 0 and doc["ok"] is True


def test_write_commands_prefer_the_running_service(capsys, tmp_path, papers_root):
    """When the service is up, client/import CLI commands go through its API."""
    from lithub import desktop
    from lithub.core import bootstrap as core_boot
    import lithub.main as m
    root, db, port = _make_root(tmp_path, "svcroot")
    ctx = core_boot.bootstrap(root, mode="write", command="test-service")
    host = "127.0.0.1"
    server, thread = desktop._serve_in_thread(m.app, host, port)
    base = f"http://{host}:{port}"
    try:
        assert desktop._wait_for_service(server, thread, base, 30)
        code, doc, err = _run_json(capsys, "--data-root", root, "client", "create",
                                   "--name", "svc-client", "--scopes", "read")
        assert code == 0 and doc["ok"] is True, (doc, err)
        svc_cid = doc["client_id"]
        svc_token = doc["token"]
        code, listed, _ = _run_json(capsys, "--data-root", root, "client", "list")
        assert code == 0 and any(c["client_id"] == svc_cid for c in listed["clients"])
        assert svc_token not in json.dumps(listed)
        # the server DB really has the row
        row = ctx.db._conn.execute(
            "SELECT credential_type FROM api_clients WHERE client_id=?",
            (svc_cid,)).fetchone()
        assert row and row[0] == "external_client"
        # import through the service
        code, doc, err = _run_json(capsys, "--data-root", root, "import",
                                   papers_root, "--no-enrich")
        assert code == 0 and doc["ok"] is True and doc["papers_count"] == 3, (doc, err)
        assert ctx.db.stats()["papers"] == 3
    finally:
        try:
            server.should_exit = True
            thread.join(timeout=10)
        except Exception:
            pass
        ctx.close()
    # after the service stopped the same client list works offline
    code, doc, _ = _run_json(capsys, "--data-root", root, "client", "list")
    assert code == 0 and any(c["client_id"] == svc_cid for c in doc["clients"])


def test_uvicorn_lifespan_bootstraps_and_releases_context(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from lithub import config
    from lithub.core.bootstrap import current_context
    from lithub.core.lock import probe_lock
    import lithub.main as m
    root, db, port = _make_root(tmp_path, "liferoot")
    monkeypatch.setattr(config, "default_root", lambda: root)
    assert current_context() is None
    with TestClient(m.app) as c:
        assert c.get("/api/v1/health").status_code == 200
        ctx = current_context()
        assert ctx is not None and ctx.mode == "write"
        assert probe_lock(root)["held"] is True
        assert (root / "secrets" / "owner_credential.dpapi").is_file()
        assert c.get("/api/v1/stats").status_code == 401
        assert m.cfg is ctx.cfg and m.db is ctx.db
    assert current_context() is None
    assert probe_lock(root)["held"] is False
    assert m.cfg is None and m.db is None


def test_serve_refuses_when_write_lock_is_held(capsys, tmp_path):
    from lithub.core import bootstrap as core_boot
    root, db, port = _make_root(tmp_path, "serveroot")
    ctx = core_boot.bootstrap(root, mode="write", command="holder")
    try:
        code, doc, err = _run_json(capsys, "--data-root", root, "serve")
        assert code == 3 and doc["error"]["code"] == "LOCK_HELD"
        assert str(ctx.lock.holder["pid"]) in doc["error"]["message"]
    finally:
        ctx.close()


def test_serve_json_reports_bind_failure_truthfully(capsys, tmp_path):
    root, db, port = _make_root(tmp_path, "servebind")
    with socket.socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy = occupied.getsockname()[1]
        code, doc, err = _run_json(capsys, "--data-root", root, "serve",
                                   "--host", "127.0.0.1", "--port", str(busy))
    assert code == 1
    assert doc["ok"] is False and doc["command"] == "serve"
    assert doc["status"] == "failed"
    assert doc["error"]["code"] == "SERVE_START_FAILED"
    from lithub.core.lock import probe_lock
    assert probe_lock(root)["held"] is False


def test_serve_json_keeps_worker_prints_off_stdout(capsys, tmp_path, monkeypatch):
    import uvicorn

    class FakeServer:
        def __init__(self, config):
            self.config = config
            self.started = False
            self.should_exit = False

        def run(self):
            print("diagnostic from background worker", flush=True)
            self.started = True

    monkeypatch.setattr(uvicorn, "Config", lambda *a, **k: object())
    monkeypatch.setattr(uvicorn, "Server", FakeServer)
    root, db, port = _make_root(tmp_path, "serveworkerout")
    code, out, err = _run(capsys, "--data-root", root, "serve", "--json")
    assert code == 0, (out, err)
    doc = json.loads(out.strip())          # stdout must be exactly one JSON doc
    assert doc["ok"] is True and doc["status"] == "running"
    assert "diagnostic from background worker" not in out
    assert "diagnostic from background worker" in err


@pytest.mark.parametrize("entry", ["desktop", "cli_serve"])
def test_fresh_process_entrypoint_syncs_main_db_before_import(
        entry, tmp_path):
    """Real-process regression for bootstrap-before-import ordering.

    Neither entry point imports lithub.main before bootstrap; the API route
    module globals must still point at the active AppContext so authenticated
    /api/v1/stats, /api/v1/papers and /api/v1/settings return 200 (not 500).
    """
    root, db, port = _make_root(tmp_path, f"fresh-{entry}")
    if entry == "desktop":
        cmd = [sys.executable, "-B", "-m", "lithub.desktop", "--ui", "none",
               "--data-root", str(root)]
    else:
        cmd = [sys.executable, "-B", "-m", "lithub", "serve",
               "--data-root", str(root), "--port", str(port)]
    env = {k: v for k, v in os.environ.items()
           if k.lower() not in ("http_proxy", "https_proxy", "all_proxy")
           and k != "PYTEST_CURRENT_TEST"}
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    proc = subprocess.Popen(
        cmd, cwd=str(Path(__file__).resolve().parents[1]), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8")
    try:
        healthy = False
        deadline = time.time() + 30.0
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                with opener.open(
                        f"http://127.0.0.1:{port}/api/v1/health",
                        timeout=1) as r:
                    if r.status == 200:
                        healthy = True
                        break
            except Exception:
                time.sleep(0.1)
        if not healthy:
            if proc.poll() is None:
                proc.terminate()
            try:
                out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate(timeout=10)
            pytest.fail(f"{entry}: server did not become healthy\n"
                        f"stdout={out[-3000:]}\nstderr={err[-3000:]}")
        from lithub.auth import owner as owner_mod
        cred = owner_mod.load_owner_credentials(root)
        token = cred.token("desktop_owner")
        for path in ("/api/v1/stats", "/api/v1/papers", "/api/v1/settings"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}",
                headers={"Authorization": f"Bearer {token}"})
            with opener.open(req, timeout=10) as r:
                assert r.status == 200, (entry, path, r.status)
                body = json.loads(r.read().decode("utf-8"))
                assert isinstance(body, (dict, list))
        # legacy /api alias uses the same switched-on globals
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/stats",
            headers={"Authorization": f"Bearer {token}"})
        with opener.open(req, timeout=10) as r:
            assert r.status == 200 and "papers" in json.loads(
                r.read().decode("utf-8"))
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate(timeout=10)
        else:
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass


def test_desktop_subcommand_forwards_data_root_for_both_entry_forms(
        monkeypatch, capsys, tmp_path):
    from lithub import desktop
    root = tmp_path / "isolated-desktop"
    seen = []

    def fake_main(argv=None):
        seen.append(list(argv or []))
        return 0

    monkeypatch.setattr(desktop, "main", fake_main)
    code, doc, err = _run_json(capsys, "--data-root", root, "desktop",
                               "--ui", "none")
    assert code == 0 and doc["ok"] is True
    args = seen[-1]
    assert "--data-root" in args
    assert Path(args[args.index("--data-root") + 1]) == root.resolve()
    assert "--ui" in args and args[args.index("--ui") + 1] == "none"

    # no subcommand normalizes to desktop and must forward the isolation flag too
    seen.clear()
    code, doc, err = _run_json(capsys, "--data-root", root, "--ui", "none")
    assert code == 0 and doc["ok"] is True
    args = seen[-1]
    assert "--data-root" in args
    assert Path(args[args.index("--data-root") + 1]) == root.resolve()


def test_desktop_selftest_and_subcommand_usage(capsys, tmp_path):
    code, doc, err = _run_json(capsys, "--data-root", tmp_path, "task")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    code, doc, err = _run_json(capsys, "--data-root", tmp_path, "tool")
    assert code == 2 and doc["error"]["code"] == "USAGE"
    # desktop --help works through the CLI passthrough (exit 0)
    from lithub import cli, desktop
    assert cli.main(["desktop", "--help"]) == 0
    out = capsys.readouterr().out
    assert "--ui" in out and "--no-browser" in out


def test_cli_exception_paths_missing_db_missing_dep_and_unexpected(capsys, tmp_path, monkeypatch):
    import lithub.cli as cli
    # exact acceptance probe: missing DB in read-only command -> exit 5 + JSON envelope
    code, doc, err = _run_json(capsys, "--data-root", tmp_path / "nonexistent-probe",
                               "search", "catalyst")
    assert code == 5 and doc["ok"] is False
    assert doc["error"]["code"] == "DB_NOT_FOUND"
    assert doc["error"]["message"]
    assert err.strip()

    root, db, port = _make_root(tmp_path)

    def missing_dep(ns):
        raise ModuleNotFoundError("No module named 'fastapi'", name="fastapi")

    monkeypatch.setattr(cli, "_cmd_version", missing_dep)
    code, doc, err = _run_json(capsys, "--data-root", root, "version")
    assert code == 6 and doc["ok"] is False
    assert doc["error"]["code"] == "MISSING_DEPENDENCY"
    assert "pip install -r requirements.txt" in doc["error"]["message"]

    token = "lh_" + "R" * 40

    def unexpected(ns):
        raise RuntimeError(f"boom token={token}")

    monkeypatch.setattr(cli, "_cmd_version", unexpected)
    code, doc, err = _run_json(capsys, "--data-root", root, "version")
    assert code == 1 and doc["ok"] is False
    assert doc["error"]["code"] == "UNEXPECTED_ERROR"
    assert token not in json.dumps(doc)
    assert "***" in doc["error"]["message"]
    assert token not in err


def test_unlock_force_dry_run_never_touches_the_lock_file(capsys, tmp_path):
    from lithub.core import lock as lock_mod
    root, db, port = _make_root(tmp_path)
    lp = root / "data" / ".lithub.lock"
    stale = json.dumps({"pid": 999999, "hostname": "old",
                        "started_at": "2020-01-01T00:00:00+00:00"})
    lp.write_text(stale, encoding="utf-8")
    before = lp.read_bytes()
    code, doc, err = _run_json(capsys, "--data-root", root, "unlock",
                               "--force", "--dry-run")
    assert code == 0 and doc["ok"] is True and doc["dry_run"] is True
    assert doc["would_release"] is True and doc["status"] is not None
    assert lp.read_bytes() == before                   # untouched by dry-run
    # non-force --dry-run reports without writing either
    code, doc, _ = _run_json(capsys, "--data-root", root, "unlock", "--dry-run")
    assert code == 0 and doc["dry_run"] is True and lp.read_bytes() == before
    # real --force still releases the stale lock
    code, doc, _ = _run_json(capsys, "--data-root", root, "unlock", "--force")
    assert code == 0 and doc["status"] == "released"
    assert lp.read_bytes() == b""

    # live OS lock: --force --dry-run refuses to touch it too
    lease = lock_mod.acquire_write_lease(root, db, app_version="pytest")
    try:
        live = lp.read_bytes()
        code, doc, _ = _run_json(capsys, "--data-root", root, "unlock",
                                 "--force", "--dry-run")
        assert code == 0 and doc["dry_run"] is True and doc["held"] is True
        assert doc["would_release"] is False
        assert lp.read_bytes() == live
        # actual --force on a live lock remains a conflict exit 3
        code, doc, _ = _run_json(capsys, "--data-root", root, "unlock", "--force")
        assert code == 3 and doc["error"]["code"] == "LOCK_HELD"
        assert lp.read_bytes() == live
    finally:
        lease.release()


def test_selftest_command_and_legacy_selftest_flag(capsys, tmp_path):
    import lithub.cli as cli
    root = tmp_path / "selftest-root"
    (root / "config").mkdir(parents=True)
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": _free_port()}}), encoding="utf-8")
    code, doc, err = _run_json(capsys, "--data-root", root, "selftest")
    assert code == 0 and doc["ok"] is True and doc["command"] == "selftest"
    assert "all checks" in err or "self-test" in err
    # legacy frozen-exe style flag normalizes to the selftest command
    code2, out2, err2 = _run(capsys, "--data-root", root, "--selftest", "--json")
    assert code2 == 0 and json.loads(out2) == doc
    # default invocation (no subcommand) normalizes to desktop
    assert cli._normalize_argv([]) == ["desktop"]
    assert cli._normalize_argv(["--ui", "none"]) == ["desktop", "--ui", "none"]
    assert cli._normalize_argv(["--no-browser"]) == ["desktop", "--no-browser"]
    assert cli._normalize_argv(["--selftest"]) == ["selftest"]
    assert cli._normalize_argv(["version", "--json"]) == ["version", "--json"]


def test_doctor_full_check_on_temp_library(capsys, tmp_path):
    root, db, port = _make_root(tmp_path)
    code, doc, err = _run_json(capsys, "--data-root", root, "doctor", "--full")
    assert code == 0, (doc.get("failed"), err)
    assets = next(c for c in doc["checks"] if c["id"] == "assets")
    assert assets["status"] == "ok"
    assert assets["data"].get("full_verify", {}).get("ok") is True


def test_testclient_lifespan_refuses_protected_real_library(tmp_path, monkeypatch):
    """An unisolated TestClient(m.app) startup must never write the protected
    real library (reproduces the acceptance probe without touching the real
    data/: a temp root is marked protected instead)."""
    import lithub.core.bootstrap as core_boot
    from lithub.core.bootstrap import current_context
    from lithub.migrations.v1_to_v2 import create_v1_database, migrate_database
    import lithub.main as m
    from fastapi.testclient import TestClient
    root = tmp_path / "probe-real"
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    assert migrate_database(db, root=root)["ok"]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "str(db)"},
                    "app": {"port": _free_port()}}).replace('"str(db)"', json.dumps(str(db))),
        encoding="utf-8")
    import lithub.config as config_mod
    monkeypatch.setattr(config_mod, "default_root", lambda: root)
    monkeypatch.setattr(core_boot, "_protected_real_roots", lambda: [root])
    assert current_context() is None
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    with pytest.raises(Exception) as ei:
        with TestClient(m.app):
            pass
    text = str(ei.value)
    assert "REAL_LIBRARY_REFUSED" in text or "protected real library" in text, text
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert not (root / "data" / ".lithub.lock").exists()
    assert not (root / "secrets").exists()
    assert current_context() is None
    assert m.cfg is None and m.db is None
