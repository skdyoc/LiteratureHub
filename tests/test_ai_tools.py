"""AI tool registry, schemas, read-only/batch policy and built-in tools (2.0-b2).

All network providers are stubbed; temporary DBs only.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from lithub.ai_tools import registry as reg
from lithub.ai_tools import service as tool_service
from lithub.ai_tools.errors import ToolError
from lithub.services import tasks as ts

EXPECTED_TOOLS = {
    "search_papers", "get_paper", "get_fulltext", "import_paper",
    "download_pdf", "convert_pdf", "update_metadata", "merge_papers",
    "undo_merge", "create_group", "list_tasks", "get_task",
    "cancel_task", "ask_knowledge_base",
}
READ_ONLY_TOOLS = {"search_papers", "get_paper", "get_fulltext",
                   "list_tasks", "get_task", "ask_knowledge_base"}
DESTRUCTIVE_TOOLS = {"merge_papers"}


def _paper(m, name="ai/p1", title="AI tool test paper", doi="10.9999/ai-1"):
    pid, _ = m.db.upsert_paper(name, import_root="test")
    m.db.set_field(pid, "title", title, "manual", 1.0)
    m.db.set_field(pid, "doi", doi, "manual", 1.0)
    m.db.set_field(pid, "kind", "article", "manual", 1.0)
    m.db.reindex_fts(pid)
    return pid


def _ui_session(client) -> str:
    r = client.post("/api/v1/auth/ui-sessions")
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _confirm_execute(client, request_id, *, session=None, decision="approve",
                     arguments=None, headers=None):
    session = session or _ui_session(client)
    h = {"X-LitHub-UI-Session": session}
    if headers:
        h.update(headers)
    r = client.post(f"/api/v1/tools/requests/{request_id}/confirm",
                    json={"decision": decision}, headers=h)
    assert r.status_code == 200, r.text
    conf = r.json()
    if decision != "approve":
        return conf
    token = conf["execution_token"]
    body = {"execution_token": token}
    if arguments is not None:
        body["arguments"] = arguments
    r2 = client.post(f"/api/v1/tools/requests/{request_id}/execute", json=body)
    assert r2.status_code == 200, r2.text
    return r2.json()


def _call_confirmed(client, name, args, *, session=None):
    r = client.post(f"/api/v1/tools/{name}/call", json={"arguments": args})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_confirmation", body
    return _confirm_execute(client, body["request_id"], session=session)


# ---------------------------------------------------------------- registry

def test_registry_has_exactly_the_first_batch_with_metadata(client):
    r = client.get("/api/v1/tools")
    assert r.status_code == 200
    body = r.json()
    assert {t["name"] for t in body["tools"]} == EXPECTED_TOOLS
    assert body["count"] == len(EXPECTED_TOOLS)
    by = {t["name"]: t for t in body["tools"]}
    for name, t in by.items():
        assert t["input_schema"]["type"] == "object"
        assert t["input_schema"].get("additionalProperties") is False
        assert isinstance(t["output_schema"], dict) and t["output_schema"]["type"] == "object"
        assert "description" in t and "timeout_s" in t and "max_output_chars" in t
        assert "idempotency" in t and "side_effects" in t and "external_sources" in t
        assert "cancellable" in t and "destructive" in t and "read_only" in t
        if name in READ_ONLY_TOOLS:
            assert t["read_only"] is True and t["mutating"] is False
        else:
            assert t["read_only"] is False and t["mutating"] is True
            assert t["requires_confirmation"] is True
        assert t["destructive"] == (name in DESTRUCTIVE_TOOLS)
    # no tool can change settings
    assert not any("setting" in n for n in by)
    # every tool schema is reachable directly
    for name in EXPECTED_TOOLS:
        s = client.get(f"/api/v1/tools/{name}/schema")
        assert s.status_code == 200 and s.json()["name"] == name


def test_tool_layer_never_touches_sqlite_or_db_internals_directly():
    root = Path(__file__).resolve().parents[1] / "lithub" / "ai_tools"
    for p in root.glob("*.py"):
        src = p.read_text(encoding="utf-8")
        assert "sqlite3.connect" not in src
        assert "db._conn" not in src
        assert "_immediate_tx" not in src
        assert "sqlite3" not in src


# --------------------------------------------------------- read-only tools

def test_search_tool_finds_short_chinese_and_doi_metadata(client):
    import lithub.main as m
    pid = _paper(m, title="海上风机尾流分析", doi="10.9876/Test.42")
    for arguments in ({"query": "风机", "mode": "substring"},
                      {"query": "https://doi.org/10.9876/test.42"}):
        response = client.post("/api/v1/tools/search_papers/call",
                               json={"arguments": arguments})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result["total"] == 1 and result["items"][0]["id"] == pid


def test_read_only_search_and_get_paper_execute_directly_and_audit(client):
    import lithub.main as m
    pid = _paper(m, "ai/search", title="Catalyst operating temperature")
    r = client.post("/api/v1/tools/search_papers/call",
                    json={"arguments": {"query": "catalyst"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "executed" and body["request_id"] is None
    assert body["result"]["count"] >= 1
    assert any(it["id"] == pid for it in body["result"]["items"])
    assert body["invocation_id"]
    # direct read-only call creates no tool_requests row, only an invocation
    rows = m.db._conn.execute("SELECT COUNT(*) FROM tool_requests").fetchone()[0]
    assert rows == 0
    inv = m.db._conn.execute(
        "SELECT outcome, request_id, confirmation_source FROM tool_invocations "
        "WHERE invocation_id=?", (body["invocation_id"],)).fetchone()
    assert inv["outcome"] == "succeeded" and inv["request_id"] is None
    assert inv["confirmation_source"] is None
    g = client.post("/api/v1/tools/get_paper/call",
                    json={"arguments": {"paper_id": pid}})
    assert g.status_code == 200 and g.json()["result"]["title"] == \
        "Catalyst operating temperature"
    # missing paper -> structured 404 error (and failed audit row)
    bad = client.post("/api/v1/tools/get_paper/call",
                      json={"arguments": {"paper_id": 999999}})
    assert bad.status_code == 404 and bad.json()["error"]["code"] == "paper_not_found"


def test_read_only_get_fulltext_uses_managed_assets_only(client):
    import lithub.main as m
    from lithub.asset_store import AssetStore
    pid = _paper(m, "ai/fulltext", title="Fulltext tool paper")
    store = AssetStore(m.cfg, m.db)
    store.upload(paper_id=pid, filename="note.md", kind="md",
                 data=b"# Fulltext\n\nhello managed fulltext content",
                 idempotency_key="ai-fulltext-md")
    r = client.post("/api/v1/tools/get_fulltext/call",
                    json={"arguments": {"paper_id": pid, "kind": "md"}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["available"] is True and "hello managed fulltext" in res["text"]
    # arbitrary local path argument is rejected by schema validation
    bad = client.post("/api/v1/tools/get_fulltext/call", json={
        "arguments": {"paper_id": pid, "path": "C:/Windows/win.ini"}})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_arguments"
    # paper without md/pdf -> honest 404
    p2 = _paper(m, "ai/fulltext2", title="No files", doi="10.9999/ai-2")
    r2 = client.post("/api/v1/tools/get_fulltext/call",
                     json={"arguments": {"paper_id": p2, "kind": "md"}})
    assert r2.status_code == 404 and r2.json()["error"]["code"] == "file_not_found"


# ------------------------------------------------------ mutating + confirm

def test_preview_has_no_side_effects_and_expires_in_ten_minutes(client):
    import lithub.main as m
    pid = _paper(m, "ai/preview", title="Preview paper")
    before_notes = m.db.paper_row(pid)["notes"]
    before_tasks = m.db._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    r = client.post("/api/v1/tools/update_metadata/call", json={
        "arguments": {"paper_id": pid, "fields": {"notes": "should not apply"}}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_confirmation"
    assert body["preview"]["note"] == "preview only - no side effects performed"
    # no business side effects yet
    assert m.db.paper_row(pid)["notes"] == before_notes
    assert m.db._conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == before_tasks
    assert m.db._conn.execute("SELECT COUNT(*) FROM tool_invocations").fetchone()[0] == 0
    created = ts.datetime.fromisoformat(body["created_at"])
    expires = ts.datetime.fromisoformat(body["expires_at"])
    assert abs((expires - created).total_seconds() - tool_service.REQUEST_TTL_S) < 2
    assert abs(tool_service.REQUEST_TTL_S - 600.0) < 0.001
    # unknown argument is rejected before any request row is created
    bad = client.post("/api/v1/tools/update_metadata/call", json={
        "arguments": {"paper_id": pid, "fields": {"notes": "x"},
                      "evil": True}})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "invalid_arguments"


def test_update_metadata_preserves_manual_provenance_and_audits(client):
    import lithub.main as m
    pid = _paper(m, "ai/update", title="Manual title", doi="10.9999/ai-upd")
    m.db.set_field(pid, "notes", "old", "filename", 0.55)
    r = client.post("/api/v1/tools/update_metadata/call", json={
        "arguments": {"paper_id": pid,
                      "fields": {"title": "AI title", "notes": "ai note"}}})
    req_id = r.json()["request_id"]
    assert r.status_code == 200
    executed = _confirm_execute(client, req_id)
    assert executed["status"] == "executed"
    result = executed["result"]
    assert result["source"] == "ai" and result["confidence"] == 0.6
    assert "notes" in result["changed"]
    assert "title" not in result["changed"]          # manual provenance wins
    row = m.db.paper_row(pid)
    assert row["title"] == "Manual title"
    assert row["notes"] == "ai note"
    prov = {p["field"]: p for p in m.db.provenance(pid)}
    assert prov["title"]["source"] == "manual"
    assert prov["notes"]["source"] == "ai" and prov["notes"]["confidence"] == 0.6
    # invocation audit row has source and sanitized summary
    inv = m.db._conn.execute(
        "SELECT * FROM tool_invocations WHERE request_id=?", (req_id,)).fetchone()
    assert inv["outcome"] == "succeeded"
    assert inv["confirmation_source"] == "local-ui"
    assert inv["tool_name"] == "update_metadata"


def test_create_group_merge_and_undo_tools_via_confirmation(client):
    import lithub.main as m
    g = _call_confirmed(client, "create_group", {"name": "AI group"})
    gid = g["result"]["group_id"]
    assert m.db.group_row(gid)["name"] == "AI group"
    a = _paper(m, "ai/m1", title="Merge one", doi="10.9999/mm1")
    b = _paper(m, "ai/m2", title="Merge two", doi="10.9999/mm1")
    merged = _call_confirmed(client, "merge_papers", {"keep_id": a, "drop_id": b})
    assert merged["result"]["merge_log_id"]
    assert m.db.paper_row(b) is None
    mlid = merged["result"]["merge_log_id"]
    undone = _call_confirmed(client, "undo_merge", {"merge_log_id": mlid})
    assert undone["result"]["restored_paper_id"] == b
    assert m.db.paper_row(b) is not None
    # task audit exists for both merge operations
    types = {t["task_type"] for t in
             client.get("/api/v1/tasks?limit=50").json()["tasks"]}
    assert {"merge", "merge_undo"} <= types


def test_import_paper_tool_rejects_arbitrary_local_paths(client, tmp_path,
                                                        papers_root):
    import lithub.main as m
    outside = tmp_path / "not_allowed"
    outside.mkdir()
    (outside / "secret.txt").write_text("nope", encoding="utf-8")
    r = client.post("/api/v1/tools/import_paper/call", json={
        "arguments": {"root": str(outside), "enrich": False}})
    assert r.status_code == 200  # preview only (no side effects yet)
    req = r.json()["request_id"]
    session = _ui_session(client)
    c = client.post(f"/api/v1/tools/requests/{req}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    assert c.status_code == 200, c.text
    token = c.json()["execution_token"]
    ex = client.post(f"/api/v1/tools/requests/{req}/execute",
                     json={"execution_token": token})
    assert ex.status_code == 403
    assert ex.json()["error"]["code"] == "import_root_not_allowed"
    assert m.db.stats()["papers"] == 0
    # allowed root (configured explicitly) works and imports non-destructively
    old_ai = dict(m.cfg._data.get("ai_tools") or {})
    m.cfg._data["ai_tools"] = {**old_ai,
                               "allowed_import_roots": [str(papers_root)]}
    try:
        res = _call_confirmed(client, "import_paper",
                              {"root": str(papers_root), "enrich": False})
        assert res["status"] == "executed"
        task_id = res["result"]["task_id"]
        m.wait_all_batches()
        task = ts.get_task(m.db, task_id)
        assert task["status"] == "succeeded"
        assert task["result"]["papers_count"] == 3
        assert m.db.stats()["papers"] == 3
    finally:
        m.cfg._data["ai_tools"] = old_ai


def test_fulltext_cursor_preserves_long_escaped_pages_and_rejects_stale_version(client):
    import lithub.main as m

    pid = _paper(m, "ai/cursor", title="Fulltext cursor paper")
    text = "中文" + "\\" * 52000 + "\t" * 25000 + "\nlast"
    m._ctx_or_503().asset_store.upload(
        paper_id=pid, filename="note.md", kind="md", data=text.encode("utf-8"), idempotency_key="cursor-md")
    url = "/api/v1/tools/get_fulltext/call"

    def read(**arguments):
        return client.post(url, json={
            "arguments": {"paper_id": pid, "max_chars": 50000, **arguments}})

    page = read().json()["result"]
    cursor = page["next_cursor"]
    assert page["has_more"] and len(page["text"]) == 50000
    assert page["source"]["start_offset"] == 0
    assert page["source"]["end_offset"] == 50000
    tail = read(cursor=cursor).json()["result"]
    assert tail["source"]["asset_version"] == page["source"]["asset_version"]
    assert tail["source"]["start_offset"] == 50000
    assert not tail["has_more"] and page["text"] + tail["text"] == text

    m._ctx_or_503().asset_store.upload(
        paper_id=pid, filename="note.md", kind="md", data=b"new text", idempotency_key="cursor-md-updated")
    response = read(cursor=cursor)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "stale_cursor"


def test_fulltext_pdf_cursor_keeps_page_boundaries(client):
    import lithub.main as m
    import pymupdf

    pid = _paper(m, "ai/pdf-cursor", title="PDF cursor paper")
    with pymupdf.open() as pdf:
        for index in range(2):
            page = pdf.new_page()
            for row in range(1, 9):
                page.insert_text((72, row * 20), f"page {index + 1} row {row} test text")
        extracted = "".join(page.get_text() for page in pdf)
        contents = pdf.tobytes()
    m._ctx_or_503().asset_store.upload(
        paper_id=pid, filename="paper.pdf", kind="pdf", data=contents,
        idempotency_key="pdf-cursor")

    args = {"paper_id": pid, "kind": "pdf", "max_chars": 100}
    seen_pages = set()
    chunks = []
    for _ in range(10):
        resp = client.post("/api/v1/tools/get_fulltext/call", json={"arguments": args})
        assert resp.status_code == 200, resp.text
        result = resp.json()["result"]
        assert result["chars"] <= 100
        chunks.append(result["text"])
        seen_pages.update(result["source"]["pages"])
        if not result["has_more"]:
            break
        args["cursor"] = result["next_cursor"]
    assert seen_pages == {1, 2}
    assert "".join(chunks) == extracted


def test_queued_import_is_idempotent_and_can_cancel_before_writing(client, tmp_path, monkeypatch):
    import lithub.main as m
    from lithub.services import operations

    ctx = m._ctx_or_503()
    root = tmp_path / "queued-import"
    root.mkdir()
    starts = []
    monkeypatch.setattr(ctx.task_manager, "spawn", lambda *args, **kw: starts.append((args, kw)))
    opts = {"idempotency_key": "import-retry", "created_by": "test"}
    first, _ = operations.queue_import_folder(m.cfg, m.db, ctx.task_manager, str(root), False, **opts)
    second, _ = operations.queue_import_folder(m.cfg, m.db, ctx.task_manager, str(root), False, **opts)
    assert first["id"] == second["id"]
    assert first["status"] == "queued" and len(starts) == 1
    assert ts.request_cancel(m.db, first["id"])["immediate"]
    (_, target), call = starts[0]
    target(*call["args"])
    assert ts.get_task(m.db, first["id"])["status"] == "cancelled"
    root.rmdir()
    replayed, details = operations.queue_import_folder(
        m.cfg, m.db, ctx.task_manager, str(root), False, **opts)
    assert replayed["id"] == first["id"] and details["reused"]


def test_running_import_stops_at_the_cancellation_checkpoint(client, tmp_path, monkeypatch):
    from threading import Event

    import lithub.main as m
    from lithub.importer import ImportReport
    from lithub.services import importing, operations

    ctx = m._ctx_or_503()
    running = Event()
    resume = Event()

    def import_at_checkpoint(cfg, db, root, enrich, *, should_cancel):
        running.set()
        assert resume.wait(timeout=5)
        return ImportReport(root=root, scanned_at="", cancelled=should_cancel())

    monkeypatch.setattr(importing, "import_folder", import_at_checkpoint)
    task, _ = operations.queue_import_folder(
        m.cfg, m.db, ctx.task_manager, str(tmp_path), False)
    tid = task["id"]
    try:
        assert running.wait(timeout=5)
        assert ts.get_task(m.db, tid)["status"] == "running"
        assert not ts.request_cancel(m.db, tid)["immediate"]
    finally:
        resume.set()
        assert ctx.task_manager.wait_task(tid, timeout=5)
    final = ts.get_task(m.db, tid)
    assert final["status"] == "cancelled"
    assert final["result"]["cancelled"] is True


def test_download_tool_keeps_ordered_plan_task_id(client, monkeypatch):
    import lithub.main as m

    pid = _paper(m, "ai/chain-plan", title="Ordered acquisition tool")
    plans = []

    def record_plan(names, ids, convert, key, created_by):
        plans.append((names, ids, convert, key, created_by))
        return {"batch_id": None, "task_id": 42, "eligible": ids}

    monkeypatch.setattr(m, "_acquisition_plan", record_plan)
    order = ["multisource", "cdp"]
    response = _call_confirmed(client, "download_pdf", {
        "paper_id": pid, "chains": order, "idempotency_key": "chain-order"})
    assert response["result"]["task_id"] == 42
    assert response["result"]["status"] == "started"
    assert plans[0][:4] == (order, [pid], False, "chain-order")


def test_task_tools_list_get_and_cancel(client):
    import lithub.main as m
    pid = _paper(m, "ai/task", title="Task tool paper")
    task, _ = ts.create_task(
        m.db, task_type="convert_md", params={"paper_ids": [pid]},
        items=[{"item_key": str(pid), "paper_id": pid}])
    tid = task["id"]
    lst = client.post("/api/v1/tools/list_tasks/call", json={"arguments": {}})
    assert lst.status_code == 200
    assert any(t["id"] == tid for t in lst.json()["result"]["tasks"])
    got = client.post("/api/v1/tools/get_task/call",
                      json={"arguments": {"task_id": tid}})
    assert got.status_code == 200
    assert got.json()["result"]["task_id"] == tid
    assert got.json()["result"]["items"][0]["paper_id"] == pid
    cancelled = _call_confirmed(client, "cancel_task", {"task_id": tid})
    assert cancelled["result"]["cancelled"] is True
    assert ts.get_task(m.db, tid)["status"] == "cancelled"
    # cancelling a terminal task returns a structured 409 conflict
    # (execute raises task_not_active; the ticket was consumed)
    r2 = client.post("/api/v1/tools/cancel_task/call",
                     json={"arguments": {"task_id": tid}})
    req2 = r2.json()["request_id"]
    session = _ui_session(client)
    c2 = client.post(f"/api/v1/tools/requests/{req2}/confirm",
                     json={"decision": "approve"},
                     headers={"X-LitHub-UI-Session": session})
    tok2 = c2.json()["execution_token"]
    ex2 = client.post(f"/api/v1/tools/requests/{req2}/execute",
                      json={"execution_token": tok2})
    assert ex2.status_code == 409 and ex2.json()["error"]["code"] == "task_not_active"


def test_ask_knowledge_base_read_only_tool_uses_fts_and_provider(client,
                                                                 monkeypatch):
    import lithub.main as m
    from lithub.connectors import ai as ai_mod
    from lithub.asset_store import AssetStore
    pid = _paper(m, "ai/kb", title="Catalyst knowledge base entry")
    AssetStore(m.cfg, m.db).upload(
        paper_id=pid, filename="kb.md", kind="md",
        data=b"# Catalyst\n\ncatalyst operating temperature is 810 K",
        idempotency_key="ai-kb-md")
    seen = {}

    def fake_chat(self, system, user, max_tokens=1024):
        seen.update(system=system, user=user, max_tokens=max_tokens)
        return "kb stub answer"

    monkeypatch.setattr(ai_mod.AiProvider, "chat", fake_chat)
    old = m.cfg._data["connectors"]["ai"]
    m.cfg._data["connectors"]["ai"] = {"provider": "ollama",
                                       "base_url": "http://127.0.0.1:9/v1",
                                       "model": "stub"}
    try:
        r = client.post("/api/v1/tools/ask_knowledge_base/call",
                        json={"arguments": {"question": "catalyst temperature"}})
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        assert res["content"] == "kb stub answer"
        assert any("ai/kb" in s["folder"] or "Catalyst" in s["title"]
                   for s in res["sources"])
        assert "文献" in seen["user"]
        assert m.db._conn.execute(
            "SELECT COUNT(*) FROM ai_runs WHERE kind='kb_ask' AND status='done'"
        ).fetchone()[0] == 1
        assert m.db.api_usage_stats().get("ai", 0) >= 1
        # no sources -> honest no_sources without calling provider
        seen.clear()
        r2 = client.post("/api/v1/tools/ask_knowledge_base/call",
                         json={"arguments": {"question": "zzzznotpresent"}})
        assert r2.status_code == 200
        assert r2.json()["result"]["status"] == "no_sources"
        assert seen == {}
    finally:
        m.cfg._data["connectors"]["ai"] = old


# -------------------------------------------------------- batch + policy

def test_batch_actions_default_off_and_limits_from_settings(client):
    import lithub.main as m
    _paper(m, "ai/b1", title="Batch one")
    _paper(m, "ai/b2", title="Batch two")
    args = {"batch": [{"query": "batch"}, {"query": "one"}]}
    r = client.post("/api/v1/tools/search_papers/call", json={"arguments": args})
    assert r.status_code == 400 and r.json()["error"]["code"] == "batch_disabled"
    # enable and set max=2 via the same settings API / config
    s = client.post("/api/v1/settings", json={"values": {
        "ai_tools.allow_batch_actions": True,
        "ai_tools.batch_max_items": 2}})
    assert s.status_code == 200 and s.json()["rejected"] == {}
    assert m.cfg.get("ai_tools.allow_batch_actions") is True
    assert m.cfg.get("ai_tools.batch_max_items") == 2
    r2 = client.post("/api/v1/tools/search_papers/call", json={"arguments": args})
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["status"] == "executed" and body["batch"] is True
    assert body["succeeded"] == 2 and body["failed"] == 0
    assert len(body["results"]) == 2 and len(body["invocations"]) == 2
    # each item has its own invocation row
    rows = m.db._conn.execute(
        "SELECT invocation_id FROM tool_invocations WHERE tool_name='search_papers' "
        "AND request_id IS NULL").fetchall()
    assert len(rows) >= 2
    # over the configured limit -> batch_too_large
    too_many = {"batch": [{"query": "a"}, {"query": "b"}, {"query": "c"}]}
    r3 = client.post("/api/v1/tools/search_papers/call",
                     json={"arguments": too_many})
    assert r3.status_code == 400 and r3.json()["error"]["code"] == "batch_too_large"
    # invalid setting value rejected and does not take effect
    bad = client.post("/api/v1/settings", json={"values": {
        "ai_tools.batch_max_items": 1001}})
    assert bad.json()["applied"] == [] and "ai_tools.batch_max_items" in bad.json()["rejected"]
    assert m.cfg.get("ai_tools.batch_max_items") == 2


def test_tool_timeout_budget_and_output_truncation(client, monkeypatch):
    import lithub.main as m
    old = dict(reg._TOOLS)
    try:
        def slow(tctx, args):
            time.sleep(0.4)
            return {"ok": True}

        reg.register(reg.ToolSpec(
            name="slow_test_tool", title="slow", description="slow test",
            input_schema={"type": "object", "properties": {},
                          "additionalProperties": False},
            read_only=True, timeout_s=0.05, handler=slow))
        r = client.post("/api/v1/tools/slow_test_tool/call", json={"arguments": {}})
        assert r.status_code == 504 and r.json()["error"]["code"] == "tool_timeout"
        inv = m.db._conn.execute(
            "SELECT outcome, error_code FROM tool_invocations WHERE "
            "tool_name='slow_test_tool' ORDER BY rowid DESC LIMIT 1").fetchone()
        assert inv["outcome"] == "failed" and inv["error_code"] == "tool_timeout"

        def huge(tctx, args):
            return {"text": "x" * 5000}

        reg.register(reg.ToolSpec(
            name="huge_test_tool", title="huge", description="huge test",
            input_schema={"type": "object", "properties": {},
                          "additionalProperties": False},
            read_only=True, max_output_chars=500, handler=huge))
        r2 = client.post("/api/v1/tools/huge_test_tool/call", json={"arguments": {}})
        assert r2.status_code == 200
        result = r2.json()["result"]
        assert result["truncated"] is True
        assert len(result["preview"]) <= 500
    finally:
        reg._TOOLS.clear()
        reg._TOOLS.update(old)
