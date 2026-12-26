"""2.0-b2 CLI: task list/show/events/cancel/retry/cleanup, acquire, and
tool list/schema/call/confirm (pure JSON stdout, exit codes, TTY rules)."""
from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

import pytest


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_root(tmp_path: Path, name: str = "cli-b2") -> tuple[Path, Path]:
    from lithub.migrations import create_v1_database, migrate_database
    root = tmp_path / name
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    assert migrate_database(db, root=root)["ok"]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": _free_port()}}), encoding="utf-8")
    return root, db


def _run_json(capsys, *args):
    from lithub import cli
    code = cli.main([str(a) for a in args])
    out, err = capsys.readouterr()
    text = out.strip()
    assert text, f"expected JSON on stdout; stderr={err}"
    doc = json.loads(text)
    assert isinstance(doc, dict)
    return code, doc, err


def _seed_task(root: Path, db: Path, *, status: str = "queued"):
    from lithub.core import bootstrap as cb
    from lithub.services import tasks as ts
    ctx = cb.bootstrap(root, mode="write", command="seed")
    try:
        pid, _ = ctx.db.upsert_paper("cli/p1", import_root="test")
        task, _ = ts.create_task(
            ctx.db, task_type="convert_md", params={"paper_ids": [pid]},
            items=[{"item_key": str(pid), "paper_id": pid}],
            legacy_job={"kind": "batch_convert", "status": "running",
                        "detail": "total=1 done=0"})
        tid = task["id"]
        if status != "queued":
            ts.start_task(ctx.db, tid, ctx.boot_id)
            ts.update_item(ctx.db, tid, item_key=str(pid), status="failed",
                           outcome="error", reason="boom", finished=True)
            ts.finish_task(ctx.db, tid, status, worker_id=ctx.boot_id,
                           error_code="BOOM", error_message="boom")
        return tid, pid
    finally:
        ctx.close()


def test_task_help_lists_all_subcommands(capsys):
    from lithub import cli
    code = cli.main(["task", "--help"])
    out = capsys.readouterr().out
    assert code == 0
    for word in ("list", "show", "events", "cancel", "retry", "cleanup"):
        assert word in out
    code = cli.main(["tool", "--help"])
    out = capsys.readouterr().out
    assert code == 0
    for word in ("list", "schema", "call", "confirm"):
        assert word in out
    code = cli.main(["acquire", "--help"])
    out = capsys.readouterr().out
    assert code == 0 and "--paper-id" in out and "--wait" in out


def test_task_list_show_events_offline_are_read_only_json(capsys, tmp_path):
    root, db = _make_root(tmp_path)
    tid, pid = _seed_task(root, db, status="failed")
    before = db.read_bytes()
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "list",
                             "--type", "convert_md", "--json")
    assert code == 0 and doc["ok"] is True and doc["count"] == 1
    assert doc["tasks"][0]["id"] == tid
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "show",
                             tid, "--json")
    assert code == 0 and doc["id"] == tid and doc["status"] == "failed"
    assert doc["items"][0]["paper_id"] == pid
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "events",
                             tid, "--json")
    assert code == 0 and doc["task_id"] == tid and doc["count"] >= 2
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "show",
                             123456, "--json")
    assert code == 5 and doc["error"]["code"] == "TASK_NOT_FOUND"
    assert db.read_bytes() == before
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False


def _insert_queued_task(db: Path, pid: int) -> int:
    import sqlite3
    with sqlite3.connect(str(db)) as c:
        cur = c.execute(
            "INSERT INTO tasks(task_type, status, params_json, params_hash, "
            "state_json, result_json, created_at, updated_at) "
            "VALUES('convert_md','queued','{}','','{}','{}','now','now')")
        tid = int(cur.lastrowid)
        c.execute(
            "INSERT INTO task_items(task_id, task_type, item_key, ordinal, "
            "item_type, paper_id, status, outcome, reason, source, via, "
            "attempts, retry_count, max_attempts, idempotency_key, "
            "inspection_required, active, result_json, updated_at) "
            "VALUES(?, 'convert_md', ?, 0, 'paper', ?, 'queued', '', '', '', '', "
            "0, 0, 3, ?, 0, 1, '{}', 'now')",
            (tid, str(pid), pid, f"convert_md:{tid}:{pid}"))
        c.commit()
    return tid


def test_task_cancel_and_cleanup_offline_and_dry_run(capsys, tmp_path):
    root, db = _make_root(tmp_path)
    _, pid = _seed_task(root, db, status="failed")
    tid = _insert_queued_task(db, pid)
    # dry-run cancel writes nothing
    before = db.read_bytes()
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "cancel",
                             tid, "--dry-run", "--json")
    assert code == 0 and doc["dry_run"] is True
    assert db.read_bytes() == before
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False
    # real offline cancel of a queued task -> immediate cancelled
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "cancel",
                             tid, "--json")
    assert code == 0 and doc["ok"] is True and doc["state"] == "cancelled"
    assert doc["immediate"] is True
    # second cancel -> conflict exit 3
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "cancel",
                             tid, "--json")
    assert code == 3 and doc["error"]["code"] == "TASK_NOT_ACTIVE"
    # cleanup dry-run then real cleanup on a terminal task with a temp file
    from lithub.core import bootstrap as cb
    from lithub.services import tasks as ts
    ctx = cb.bootstrap(root, mode="write", command="cleanup-seed")
    try:
        task, _ = ts.create_task(
            ctx.db, task_type="other", params={}, items=[])
        ctid = task["id"]
        ts.start_task(ctx.db, ctid, ctx.boot_id)
        ts.finish_task(ctx.db, ctid, "failed", worker_id=ctx.boot_id)
        tmp_root = ts.task_temp_root(root, ctid)
        tmp_root.mkdir(parents=True, exist_ok=True)
        f = tmp_root / "left.bin"
        f.write_bytes(b"x")
        ts.add_artifact(ctx.db, ctid, kind="tmp", scope="task_temp",
                        label="left", path=f)
    finally:
        ctx.close()
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "cleanup",
                             ctid, "--dry-run", "--json")
    assert code == 0 and doc["dry_run"] is True and f.exists()
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "cleanup",
                             ctid, "--json")
    assert code == 0 and doc["cleaned"] == [str(f)] and not f.exists()


def test_task_retry_offline_runs_new_task_and_keeps_original(capsys, tmp_path,
                                                             monkeypatch):
    root, db = _make_root(tmp_path)
    tid, pid = _seed_task(root, db, status="failed")
    import lithub.main as m
    from lithub.services import tasks as ts
    monkeypatch.setattr(m, "_convert_one",
                        lambda p: {"status": "converted", "md_path": "x.md",
                                   "images": 0})
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "retry",
                             tid, "--json")
    assert code == 0, doc
    assert doc["ok"] is True and doc["source_task_id"] == tid
    new_id = doc["task_id"]
    assert new_id != tid
    # offline CLI waits for the retried task to finish
    assert doc["task"]["status"] == "succeeded"
    from lithub.core import bootstrap as cb
    ctx = cb.bootstrap(root, mode="read", command="verify")
    try:
        orig = ts.get_task(ctx.db, tid)
        new = ts.get_task(ctx.db, new_id)
        assert orig["status"] == "failed"      # original audit preserved
        assert new["retry_of_task_id"] == tid
        assert ts.list_items(ctx.db, new_id)[0]["status"] == "succeeded"
    finally:
        ctx.close()


def test_tool_call_dry_run_and_validation(capsys, tmp_path):
    root, db = _make_root(tmp_path)
    code, doc, _ = _run_json(
        capsys, "--data-root", root, "tool", "call", "search_papers",
        "--arguments", '{"query": "catalyst"}', "--dry-run", "--json")
    assert code == 0 and doc["ok"] is True and doc["dry_run"] is True
    assert doc["tool_name"] == "search_papers"
    assert doc["canonical_args_hash"]
    assert not (root / "data" / ".lithub.lock").exists()
    code, doc, _ = _run_json(
        capsys, "--data-root", root, "tool", "call", "get_paper",
        "--arguments", '{"paper_id": "not-int"}', "--dry-run", "--json")
    assert code == 2 and doc["error"]["code"] == "invalid_arguments"
    code, doc, _ = _run_json(
        capsys, "--data-root", root, "tool", "call", "no_such_tool",
        "--dry-run", "--json")
    assert code == 5 and doc["error"]["code"] == "tool_not_found"


def test_tool_confirm_non_tty_refused_without_http(capsys, tmp_path, monkeypatch):
    from lithub import cli
    root, db = _make_root(tmp_path)
    called = []
    monkeypatch.setattr(cli, "_service_alive", lambda cfg: True)
    monkeypatch.setattr(cli, "_http",
                        lambda *a, **k: called.append((a, k)) or (200, {}))
    code = cli.main(["--data-root", str(root), "tool", "confirm", "tr_x",
                     "--json"])
    out, err = capsys.readouterr()
    doc = json.loads(out.strip())
    assert code == 4 and doc["error"]["code"] == "NOT_A_TTY"
    assert called == []


class _FakeIn:
    def __init__(self, line: str):
        self.line = line

    def isatty(self):
        return True

    def readline(self):
        return self.line + "\n"


class _FakeOut:
    def __init__(self, inner):
        self.inner = inner
        self.buf: list[str] = []

    def write(self, s):
        self.buf.append(s)
        self.inner.write(s)

    def flush(self):
        self.inner.flush()

    def isatty(self):
        return True

    def reconfigure(self, **kw):
        pass


def test_tool_confirm_tty_challenge_flow_single_json_no_token_leak(capsys,
                                                                  tmp_path,
                                                                  monkeypatch):
    from lithub import cli
    root, db = _make_root(tmp_path)
    state = {"calls": [], "confirmed": False}

    def fake_http(method, url, token=None, body=None, timeout=120.0,
                  headers=None):
        state["calls"].append((method, url, body, dict(headers or {})))
        if method == "GET" and "/api/v1/tools/requests/tr_1" in url:
            return 200, {"request_id": "tr_1", "tool_name": "update_metadata",
                         "status": "pending_confirmation",
                         "preview": {"read_only": False, "batch": False,
                                     "arguments": {"paper_id": 1}}}
        if method == "GET" and "/api/v1/tools/requests/tr_2" in url:
            return 200, {"request_id": "tr_2", "tool_name": "update_metadata",
                         "status": "pending_confirmation",
                         "preview": {"read_only": False, "batch": False,
                                     "arguments": {"paper_id": 1}}}
        if url.endswith("/auth/cli-tty/begin"):
            return 200, {"proof_id": "p1", "challenge": "ABCD-1234"}
        if url.endswith("/auth/cli-tty/complete"):
            assert body["response"] == "confirm ABCD-1234"
            return 200, {"token": "lh_cli_" + "S" * 30}
        if url.endswith("/confirm"):
            assert headers.get("X-LitHub-CLI-TTY") == "lh_cli_" + "S" * 30
            return 200, {"request_id": "tr_1", "status": "approved",
                         "execution_token": "lh_tkt_" + "K" * 30}
        if url.endswith("/execute"):
            assert body["execution_token"] == "lh_tkt_" + "K" * 30
            return 200, {"status": "executed", "request_id": "tr_1",
                         "result": {"changed": {"notes": "x"}}}
        raise AssertionError((method, url))

    monkeypatch.setattr(cli, "_read_cfg", lambda ns, root=None: _dummy_cfg(root))
    monkeypatch.setattr(cli, "_service_alive", lambda cfg: True)
    monkeypatch.setattr(cli, "_service_token", lambda root, role="cli_owner": "lh_owner")
    monkeypatch.setattr(cli, "_base_url", lambda cfg: "http://127.0.0.1:8765")
    monkeypatch.setattr(cli, "_http", fake_http)
    orig_stdout = sys.stdout
    fake_out = _FakeOut(orig_stdout)
    monkeypatch.setattr(sys, "stdout", fake_out)
    monkeypatch.setattr(sys, "stdin", _FakeIn("confirm ABCD-1234"))
    code = cli.main(["--data-root", str(root), "tool", "confirm", "tr_1",
                     "--json"])
    out_text = "".join(fake_out.buf)
    assert code == 0, out_text
    doc = json.loads(out_text.strip())        # exactly one JSON document
    assert doc["ok"] is True and doc["request_id"] == "tr_1"
    assert doc["status"] == "executed"
    assert doc["result"] == {"changed": {"notes": "x"}}
    # execution token is never echoed to stdout JSON
    assert "lh_tkt_" + "K" * 30 not in out_text
    assert "lh_cli_" + "S" * 30 not in out_text
    # wrong confirmation word refuses before complete/confirm/execute
    state["calls"].clear()
    fake_out2 = _FakeOut(orig_stdout)
    monkeypatch.setattr(sys, "stdout", fake_out2)
    monkeypatch.setattr(sys, "stdin", _FakeIn("yes"))
    code2 = cli.main(["--data-root", str(root), "tool", "confirm", "tr_2",
                      "--json"])
    out2 = "".join(fake_out2.buf)
    assert code2 == 4
    doc2 = json.loads(out2.strip())
    assert doc2["error"]["code"] == "NOT_CONFIRMED"
    urls = [c[1] for c in state["calls"]]
    assert any("/tools/requests/tr_2" in u for u in urls)
    assert not any(u.endswith("/execute") or u.endswith("/confirm") for u in urls)


def _dummy_cfg(root: Path):
    class _C:
        def __init__(self):
            self.root = root

        def get(self, key, default=None):
            return default

        def resolve_data_path(self, p):
            return Path(root) / str(p)

    return _C()


def test_acquire_cli_dry_run_and_offline_completion(capsys, tmp_path,
                                                    monkeypatch):
    from lithub.core import bootstrap as cb
    from lithub.acquire.base import AcquireChain
    root, db = _make_root(tmp_path, "cli-acquire")
    ctx = cb.bootstrap(root, mode="write", command="seed-acquire")
    try:
        pid, _ = ctx.db.upsert_paper("acq/p1", import_root="test")
        ctx.db.set_field(pid, "doi", "10.9999/cli-acq", "manual", 1.0)
        ctx.db.set_field(pid, "title", "CLI acquire paper", "manual", 1.0)
        ctx.db.set_field(pid, "kind", "article", "manual", 1.0)
    finally:
        ctx.close()
    from lithub import acquire as acquire_mod
    chain = acquire_mod.get("multisource", None)
    # dry-run against the built-in chain: no lock, no writes, no network
    before = db.read_bytes()
    code, doc, _ = _run_json(capsys, "--data-root", root, "acquire",
                             "--paper-id", pid, "--chain", "multisource",
                             "--dry-run", "--json")
    assert code == 0, doc
    assert doc["ok"] is True and doc["dry_run"] is True
    assert doc["paper_ids"] == [pid] and doc["chain"] == "multisource"
    assert db.read_bytes() == before
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False

    # offline acquisition with a deterministic fake framework chain
    pymupdf = pytest.importorskip("pymupdf")

    def make_pdf(path: Path, text: str) -> Path:
        doc = pymupdf.open()
        page = doc.new_page()
        y = 72
        words = (text + " reference material " * 30).split()
        line = ""
        for w in words:
            if len(line) + len(w) + 1 > 85:
                page.insert_text((72, y), line)
                y += 14
                line = w
            else:
                line = (line + " " + w).strip()
        if line:
            page.insert_text((72, y), line)
        doc.save(str(path))
        doc.close()
        return path

    class _CliChain(AcquireChain):
        NAME = "cli_test_chain"
        LABEL = "CLI test chain"
        SUMMARY = "deterministic test chain"

        def fetch(self, paper, workdir, ctx):
            p = make_pdf(Path(workdir) / "paper.pdf",
                         f"doi {paper['doi']} {paper['title']}")
            return {"status": "downloaded", "pdf_path": str(p), "via": "cli_test"}

    fake_chain = _CliChain()
    monkeypatch.setattr(acquire_mod, "get",
                        lambda name, cfg=None: fake_chain if name == "cli_test_chain" else chain)
    code, doc, _ = _run_json(capsys, "--data-root", root, "acquire",
                             "--paper-id", pid, "--chain", "cli_test_chain",
                             "--wait", "--json")
    assert code == 0, doc
    assert doc["ok"] is True and doc["mode"] == "offline"
    assert doc["status"] == "succeeded"
    assert doc["result"]["downloaded"] == 1
    assert doc["result"]["sources"][str(pid)] == "cli_test"
    # paper now has PDF and the persistent task is in the database
    from lithub.services import tasks as ts
    rctx = cb.bootstrap(root, mode="read", command="verify-cli-acq")
    try:
        assert rctx.db.paper_row(pid)["pdf_status"] == "available"
        tasks = ts.list_tasks(rctx.db, task_type="acquire")
        assert tasks and tasks[0]["status"] == "succeeded"
        assert tasks[0]["created_by"] == "cli"
        items = ts.list_items(rctx.db, tasks[0]["id"])
        assert items[0]["status"] == "succeeded"
        assert items[0]["outcome"] == "downloaded"
    finally:
        rctx.close()


def test_task_retry_missing_offline_is_not_found_json(capsys, tmp_path):
    root, db = _make_root(tmp_path, "cli-retry-missing")
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "retry",
                             123456, "--json")
    assert code == 5, doc
    assert doc["ok"] is False and doc["error"]["code"] == "TASK_NOT_FOUND"
    assert doc["error"]["details"] == {"task_id": 123456}
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False


def test_task_retry_http_conflict_is_not_swallowed_as_retry_failed(
        capsys, tmp_path, monkeypatch):
    from fastapi import HTTPException
    from lithub.core import bootstrap as cb
    from lithub.services import tasks as ts
    root, db = _make_root(tmp_path, "cli-retry-conflict")
    ctx = cb.bootstrap(root, mode="write", command="seed-cdp-retry")
    try:
        pid, _ = ctx.db.upsert_paper("retry/cdp1", import_root="test")
        task, _ = ts.create_task(
            ctx.db, task_type="cdp_batch", params={"paper_ids": [pid]},
            items=[{"item_key": str(pid), "paper_id": pid}])
        tid = task["id"]
        ts.start_task(ctx.db, tid, ctx.boot_id)
        ts.update_item(ctx.db, tid, item_key=str(pid), status="failed",
                       outcome="error", reason="boom", finished=True)
        ts.finish_task(ctx.db, tid, "failed", worker_id=ctx.boot_id,
                       error_code="X", error_message="boom")
    finally:
        ctx.close()
    import lithub.main as m

    def busy(*a, **k):
        raise HTTPException(409, "cdp single-flight busy")

    monkeypatch.setattr(m, "_start_cdp_batch", busy)
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "retry",
                             tid, "--json")
    assert code == 3, doc
    assert doc["ok"] is False and doc["error"]["code"] == "CONFLICT"
    assert doc["error"]["code"] != "RETRY_FAILED"
    from lithub.core.lock import probe_lock, read_lock_info
    assert read_lock_info(root) is None
    assert probe_lock(root)["held"] is False


def test_online_cli_task_tool_and_acquire_branches(capsys, tmp_path,
                                                   monkeypatch):
    from lithub import cli
    from lithub import acquire as acquire_mod
    root, db = _make_root(tmp_path, "cli-online")
    calls: list[tuple] = []

    def fake_http(method, url, token=None, body=None, timeout=120.0,
                  headers=None):
        calls.append((method, url, token, body, dict(headers or {})))
        assert token == "lh_owner"
        if method == "GET" and "/api/v1/tasks?" in url:
            return 200, {"tasks": [{"id": 7, "task_type": "convert_md",
                                    "status": "failed"}],
                         "count": 1, "limit": 10, "offset": 0}
        if method == "GET" and url.endswith("/api/v1/tasks/7"):
            return 200, {"id": 7, "task_type": "convert_md",
                         "status": "failed", "items": []}
        if method == "GET" and "/api/v1/tasks/7/events?" in url:
            return 200, {"task_id": 7, "count": 1,
                         "events": [{"id": 1, "event_type": "task_created"}]}
        if method == "GET" and url.endswith("/api/v1/tasks/999"):
            return 404, {"error": {"code": "TASK_NOT_FOUND",
                                   "message": "task 999 not found",
                                   "details": None}}
        if method == "POST" and url.endswith("/api/v1/tools/search_papers/call"):
            return 200, {"tool_name": "search_papers",
                         "status": "pending_confirmation",
                         "request_id": "tr_online_1", "preview": {}}
        if method == "POST" and url.endswith("/api/v1/acquire/batch"):
            return 200, {"task_id": 42, "batch_id": 9, "eligible": [1],
                         "rejected": [], "reused": False}
        if method == "GET" and url.endswith("/api/v1/tasks/42"):
            return 200, {"id": 42, "task_type": "acquire",
                         "status": "succeeded", "error_code": "",
                         "error_message": ""}
        if method == "GET" and url.endswith("/api/v1/tasks/42/result"):
            return 200, {"task_id": 42, "status": "succeeded",
                         "result": {"downloaded": 1,
                                    "sources": {"1": "fake"}}}
        raise AssertionError((method, url, body))

    monkeypatch.setattr(cli, "_read_cfg", lambda ns, root=None: _dummy_cfg(root))
    monkeypatch.setattr(cli, "_service_alive", lambda cfg: True)
    monkeypatch.setattr(cli, "_service_token",
                        lambda root, role="cli_owner": "lh_owner")
    monkeypatch.setattr(cli, "_base_url", lambda cfg: "http://127.0.0.1:8765")
    monkeypatch.setattr(cli, "_http", fake_http)
    monkeypatch.setattr(acquire_mod, "get", lambda name, cfg=None: object())

    # task list/show/events over the service API (single JSON docs)
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "list",
                             "--type", "convert_md", "--limit", "10",
                             "--json")
    assert code == 0 and doc["ok"] is True and doc["count"] == 1
    assert doc["tasks"][0]["id"] == 7
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "show", 7,
                             "--json")
    assert code == 0 and doc["id"] == 7 and doc["action"] == "show"
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "events", 7,
                             "--json")
    assert code == 0 and doc["task_id"] == 7 and doc["count"] == 1
    code, doc, _ = _run_json(capsys, "--data-root", root, "task", "show", 999,
                             "--json")
    assert code == 5 and doc["error"]["code"] == "TASK_NOT_FOUND"
    assert any("/api/v1/tasks?task_type=convert_md" in c[1] for c in calls)

    # tool call over the service API
    calls.clear()
    code, doc, _ = _run_json(
        capsys, "--data-root", root, "tool", "call", "search_papers",
        "--arguments", '{"query": "x"}', "--idempotency-key", "tool-k1",
        "--json")
    assert code == 0 and doc["ok"] is True
    assert doc["status"] == "pending_confirmation"
    assert doc["request_id"] == "tr_online_1"
    call = [c for c in calls if c[1].endswith("/tools/search_papers/call")]
    assert len(call) == 1 and call[0][3] == {
        "arguments": {"query": "x"}, "idempotency_key": "tool-k1"}

    # acquire --wait over the service API
    calls.clear()
    code, doc, _ = _run_json(
        capsys, "--data-root", root, "acquire", "--paper-id", 1,
        "--chain", "multisource", "--wait", "--timeout", "5", "--json")
    assert code == 0 and doc["ok"] is True and doc["mode"] == "service"
    assert doc["task_id"] == 42 and doc["status"] == "succeeded"
    assert doc["result"]["downloaded"] == 1
    post = [c for c in calls if c[0] == "POST"]
    assert len(post) == 1 and post[0][1].endswith("/api/v1/acquire/batch")
    assert post[0][3]["paper_ids"] == [1]
    assert post[0][3]["chain"] == "multisource"
