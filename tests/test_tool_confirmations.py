"""AI tool confirmation flow (2.0-b2): preview -> confirm -> execute,
human/local-ui/cli-tty/headless modes, one-time tickets, expiry, restart
revocation, audit + log redaction, UI session and CLI TTY proof.  Temp DBs.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest

from lithub.core import bootstrap as core_boot
from lithub.auth.ui_sessions import UiSessionRegistry
from lithub.auth.cli_tty import CliTtyRegistry


def _paper(m, name="conf/p1", title="Confirmation test paper"):
    pid, _ = m.db.upsert_paper(name, import_root="test")
    m.db.set_field(pid, "title", title, "manual", 1.0)
    m.db.set_field(pid, "doi", "10.9999/conf-1", "manual", 1.0)
    m.db.set_field(pid, "kind", "article", "manual", 1.0)
    m.db.reindex_fts(pid)
    return pid


def _ui(client) -> str:
    r = client.post("/api/v1/auth/ui-sessions")
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _external(client, name: str, scopes: list[str]) -> dict:
    r = client.post("/api/v1/clients", json={"name": name, "scopes": scopes})
    assert r.status_code == 200, r.text
    return r.json()


def _auth(tok: str) -> dict:
    return {"Authorization": f"Bearer {tok}"}


def _preview(client, token: str, pid: int, notes: str = "ai note"):
    r = client.post("/api/v1/tools/update_metadata/call",
                    headers=_auth(token),
                    json={"arguments": {"paper_id": pid,
                                        "fields": {"notes": notes}}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_confirmation"
    return body


# --------------------------------------------------------------- UI session

def test_ui_session_endpoint_only_desktop_owner_and_memory_only(client):
    import lithub.main as m
    ctx = core_boot.current_context()
    cli_tok = ctx.owner.token("cli_owner")
    r = client.post("/api/v1/auth/ui-sessions", headers=_auth(cli_tok))
    assert r.status_code == 403
    ext = _external(client, "ui-ext", ["tools:read", "tools:confirm"])
    r = client.post("/api/v1/auth/ui-sessions", headers=_auth(ext["token"]))
    assert r.status_code == 403
    r = client.post("/api/v1/auth/ui-sessions")
    assert r.status_code == 200
    body = r.json()
    assert body["token"].startswith("lh_ui_") and body["boot_id"] == ctx.boot_id
    # only hashes are stored in memory; a fresh registry rejects the token
    assert body["token"] not in ctx.ui_sessions._by_hash
    ver = ctx.ui_sessions.verify(
        body["token"], client_id=ctx.owner.client_id("desktop_owner"),
        credential_type="desktop_owner", boot_id=ctx.boot_id)
    assert ver["ok"] is True
    fresh = UiSessionRegistry(ctx.boot_id)
    assert fresh.verify(body["token"], boot_id=ctx.boot_id)["ok"] is False
    # TTL expiry
    short = UiSessionRegistry("boot", ttl_s=1, clock=lambda: 100.0)
    tok = short.issue("client_x")["token"]
    assert short.verify(tok, boot_id="boot")["ok"] is True
    short._clock = lambda: 200.0
    assert short.verify(tok, boot_id="boot")["ok"] is False


# ---------------------------------------------------------------- human mode

def test_human_mode_ui_session_confirm_and_one_time_execute(client):
    import lithub.main as m
    pid = _paper(m)
    req = _preview(client, core_boot.current_context().owner.token("desktop_owner"), pid)
    req_id = req["request_id"]
    # no UI session -> 403
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ui_session_required"
    # wrong session token -> 403
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": "lh_ui_wrongwrongwrong"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ui_session_invalid"
    session = _ui(client)
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    assert r.status_code == 200, r.text
    conf = r.json()
    assert conf["status"] == "approved"
    assert conf["confirmation_source"] == "local-ui"
    tok = conf["execution_token"]
    assert tok.startswith("lh_tkt_")
    # DB only stores a hash, never the plaintext ticket
    row = m.db._conn.execute(
        "SELECT * FROM tool_requests WHERE request_id=?", (req_id,)).fetchone()
    assert row["status"] == "approved"
    assert row["execution_token_hash"] and row["execution_token_hash"] != tok
    assert len(row["execution_token_hash"]) == 64
    assert tok not in json.dumps(dict(row), ensure_ascii=False, default=str)
    # wrong ticket rejected (not consumed)
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    json={"execution_token": "lh_tkt_wrongwrongwrong"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "invalid_execution_token"
    # correct ticket executes once
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    json={"execution_token": tok})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "executed" and body["result"]["changed"]["notes"] == "ai note"
    assert m.db.paper_row(pid)["notes"] == "ai note"
    # replay -> 409
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    json={"execution_token": tok})
    assert r.status_code == 409 and r.json()["error"]["code"] == "request_already_used"


def test_human_mode_reject_then_cannot_confirm_or_execute(client):
    import lithub.main as m
    pid = _paper(m, "conf/rej", title="Reject me")
    req = _preview(client, core_boot.current_context().owner.token("desktop_owner"), pid)
    req_id = req["request_id"]
    session = _ui(client)
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "reject", "reason": "too risky"},
                    headers={"X-LitHub-UI-Session": session})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    assert r.status_code == 409 and r.json()["error"]["code"] == "request_rejected"
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    json={"execution_token": "lh_tkt_x"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "request_rejected"


def test_human_mode_external_token_cannot_confirm_even_with_scopes(client):
    import lithub.main as m
    ctx = core_boot.current_context()
    pid = _paper(m, "conf/ext", title="External human mode")
    ext = _external(client, "ext-writer",
                    ["tools:write", "tools:confirm"])
    req = _preview(client, ext["token"], pid, notes="by external")
    req_id = req["request_id"]
    assert req["caller_id"] == ext["client_id"]
    assert req["credential_type"] == "external_client"
    # external even with tools:write + tools:confirm -> 403 in human mode
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(ext["token"]),
                    json={"decision": "approve"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "confirmation_source_not_allowed"
    # fake UI session header cannot help an external token
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers={**_auth(ext["token"]),
                             "X-LitHub-UI-Session": _ui(client)},
                    json={"decision": "approve"})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "confirmation_source_not_allowed"
    # the human owner may confirm another caller's request via local-ui and
    # is bound as the executor
    session = _ui(client)
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    assert r.status_code == 200, r.text
    conf = r.json()
    assert conf["caller_id"] == ext["client_id"]
    assert conf["executor_caller_id"] == ctx.owner.client_id("desktop_owner")
    tok = conf["execution_token"]
    # external cannot execute someone else's ticket
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    headers=_auth(ext["token"]),
                    json={"execution_token": tok})
    assert r.status_code == 403 and r.json()["error"]["code"] == "caller_mismatch"
    # owner executes it
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    json={"execution_token": tok})
    assert r.status_code == 200 and r.json()["status"] == "executed"
    assert m.db.paper_row(pid)["notes"] == "by external"


# ----------------------------------------------------------------- cli-tty

def test_cli_tty_proof_is_bound_one_time_and_issues_cli_tty_source(client):
    import lithub.main as m
    ctx = core_boot.current_context()
    cli_tok = ctx.owner.token("cli_owner")
    pid = _paper(m, "conf/cli", title="CLI TTY paper")
    req = _preview(client, cli_tok, pid, notes="from cli")
    req_id = req["request_id"]
    # desktop owner cannot begin cli tty proof
    r = client.post("/api/v1/auth/cli-tty/begin",
                    json={"request_id": req_id})
    assert r.status_code == 403
    # cli_owner begin -> challenge
    r = client.post("/api/v1/auth/cli-tty/begin", headers=_auth(cli_tok),
                    json={"request_id": req_id})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["challenge"] and b["proof_id"]
    # wrong challenge -> rejected
    r = client.post("/api/v1/auth/cli-tty/complete", headers=_auth(cli_tok),
                    json={"proof_id": b["proof_id"], "response": "confirm wrong",
                          "request_id": req_id})
    assert r.status_code == 403
    # begin again and complete with exact confirm <challenge>
    r = client.post("/api/v1/auth/cli-tty/begin", headers=_auth(cli_tok),
                    json={"request_id": req_id})
    b = r.json()
    r = client.post("/api/v1/auth/cli-tty/complete", headers=_auth(cli_tok),
                    json={"proof_id": b["proof_id"],
                          "response": f"confirm {b['challenge']}",
                          "request_id": req_id})
    assert r.status_code == 200, r.text
    proof_tok = r.json()["token"]
    assert proof_tok.startswith("lh_cli_")
    # missing proof header -> 403
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(cli_tok), json={"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "cli_tty_proof_required"
    # valid proof -> approved source cli-tty
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers={**_auth(cli_tok), "X-LitHub-CLI-TTY": proof_tok},
                    json={"decision": "approve"})
    assert r.status_code == 200, r.text
    conf = r.json()
    assert conf["confirmation_source"] == "cli-tty"
    assert conf["executor_caller_id"] == ctx.owner.client_id("cli_owner")
    assert conf["execution_token"].startswith("lh_tkt_")
    # proof token is one-time: a second request cannot reuse it
    req2 = _preview(client, cli_tok, pid, notes="from cli 2")
    r = client.post(f"/api/v1/tools/requests/{req2['request_id']}/confirm",
                    headers={**_auth(cli_tok), "X-LitHub-CLI-TTY": proof_tok},
                    json={"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "cli_tty_invalid"
    # execute by cli_owner with ticket
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    headers=_auth(cli_tok),
                    json={"execution_token": conf["execution_token"]})
    assert r.status_code == 200 and r.json()["status"] == "executed"
    assert m.db.paper_row(pid)["notes"] == "from cli"


def test_cli_tty_registry_expiry_and_attempt_limit():
    reg = CliTtyRegistry("boot", ttl_s=120)
    b = reg.begin("cli", request_id="tr_1")
    comp = reg.complete(b["proof_id"], f"confirm {b['challenge']}",
                        client_id="cli", request_id="tr_1")
    assert comp["ok"] and comp["token"].startswith("lh_cli_")
    ver = reg.verify(comp["token"], client_id="cli", request_id="tr_1",
                     boot_id="boot")
    assert ver["ok"] is True
    # wrong request / client / boot rejected
    assert reg.verify(comp["token"], client_id="other", request_id="tr_1",
                      boot_id="boot")["ok"] is False
    assert reg.verify(comp["token"], client_id="cli", request_id="tr_2",
                      boot_id="boot")["ok"] is False
    assert reg.verify(comp["token"], client_id="cli", request_id="tr_1",
                      boot_id="other")["ok"] is False
    # expired proof registry clock simulation
    exp = CliTtyRegistry("boot", ttl_s=1, clock=lambda: 100.0)
    b2 = exp.begin("cli")
    c2 = exp.complete(b2["proof_id"], f"confirm {b2['challenge']}",
                      client_id="cli", ttl_s=0)
    assert c2["ok"] is True
    assert exp.verify(c2["token"], client_id="cli", boot_id="boot")["ok"] is False


# ---------------------------------------------------------------- headless

def test_headless_mode_external_self_confirm_requires_scopes_and_caller(client):
    import lithub.main as m
    r = client.post("/api/v1/settings", json={"values": {
        "ai_tools.confirmation_mode": "headless"}})
    assert r.status_code == 200 and r.json()["rejected"] == {}
    pid = _paper(m, "conf/headless", title="Headless paper")
    a = _external(client, "headless-a", ["tools:write", "tools:confirm"])
    b = _external(client, "headless-b", ["tools:write", "tools:confirm"])
    c = _external(client, "headless-c", ["tools:read", "tools:confirm"])
    d = _external(client, "headless-d", ["tools:write"])
    req = _preview(client, a["token"], pid, notes="headless note")
    req_id = req["request_id"]
    # other client cannot confirm A's request
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(b["token"]), json={"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "caller_mismatch"
    # missing tools:write -> 403 insufficient_scope
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(c["token"]), json={"decision": "approve"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"
    # missing tools:confirm -> middleware 403
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(d["token"]), json={"decision": "approve"})
    assert r.status_code == 403
    # A self-confirms -> source api-headless
    r = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    headers=_auth(a["token"]), json={"decision": "approve"})
    assert r.status_code == 200, r.text
    conf = r.json()
    assert conf["confirmation_source"] == "api-headless"
    assert conf["executor_caller_id"] == a["client_id"]
    tok = conf["execution_token"]
    # B cannot execute A's ticket
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    headers=_auth(b["token"]), json={"execution_token": tok})
    assert r.status_code == 403 and r.json()["error"]["code"] == "caller_mismatch"
    # A executes
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    headers=_auth(a["token"]), json={"execution_token": tok})
    assert r.status_code == 200 and r.json()["status"] == "executed"
    assert m.db.paper_row(pid)["notes"] == "headless note"
    # replay by A -> 409
    r = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                    headers=_auth(a["token"]), json={"execution_token": tok})
    assert r.status_code == 409 and r.json()["error"]["code"] == "request_already_used"
    # read-only tool for token with tools:read executes directly
    r = client.post("/api/v1/tools/search_papers/call",
                    headers=_auth(c["token"]),
                    json={"arguments": {"query": "headless"}})
    assert r.status_code == 200 and r.json()["status"] == "executed"


# ---------------------------------------------------------- always_preview

def test_always_preview_forces_even_read_only_tools_through_preview(client):
    import lithub.main as m
    r = client.post("/api/v1/settings", json={"values": {
        "ai_tools.confirmation_mode": "always_preview"}})
    assert r.status_code == 200 and r.json()["rejected"] == {}
    _paper(m, "conf/ap", title="Always preview paper")
    r = client.post("/api/v1/tools/search_papers/call",
                    json={"arguments": {"query": "preview"}})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "pending_confirmation" and body["request_id"]
    # no invocation happened yet
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM tool_invocations").fetchone()[0] == 0
    session = _ui(client)
    c = client.post(f"/api/v1/tools/requests/{body['request_id']}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    assert c.status_code == 200 and c.json()["confirmation_source"] == "local-ui"
    tok = c.json()["execution_token"]
    ex = client.post(f"/api/v1/tools/requests/{body['request_id']}/execute",
                     json={"execution_token": tok})
    assert ex.status_code == 200 and ex.json()["status"] == "executed"
    # external token with write+confirm is still refused in always_preview
    ext = _external(client, "ap-ext", ["tools:write", "tools:confirm"])
    req2 = _preview(client, ext["token"], _paper(m, "conf/ap2", title="AP2"))
    r2 = client.post(f"/api/v1/tools/requests/{req2['request_id']}/confirm",
                     headers=_auth(ext["token"]), json={"decision": "approve"})
    assert r2.status_code == 403
    assert r2.json()["error"]["code"] == "confirmation_source_not_allowed"


# ------------------------------------- arguments change / expiry / spoofing

def test_arguments_changed_rejected_without_consuming_ticket(client):
    import lithub.main as m
    pid = _paper(m, "conf/args", title="Arguments paper")
    req = _preview(client, core_boot.current_context().owner.token("desktop_owner"),
                   pid, notes="original")
    req_id = req["request_id"]
    session = _ui(client)
    c = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": session})
    tok = c.json()["execution_token"]
    bad = client.post(f"/api/v1/tools/requests/{req_id}/execute", json={
        "execution_token": tok,
        "arguments": {"paper_id": pid, "fields": {"notes": "tampered"}}})
    assert bad.status_code == 409 and bad.json()["error"]["code"] == "arguments_changed"
    assert m.db.paper_row(pid)["notes"] in (None, "")
    row = m.db._conn.execute(
        "SELECT status FROM tool_requests WHERE request_id=?", (req_id,)).fetchone()
    assert row["status"] == "approved"  # ticket not consumed by a bad attempt
    ok = client.post(f"/api/v1/tools/requests/{req_id}/execute", json={
        "execution_token": tok,
        "arguments": {"paper_id": pid, "fields": {"notes": "original"}}})
    assert ok.status_code == 200 and ok.json()["status"] == "executed"
    assert m.db.paper_row(pid)["notes"] == "original"
    # a ticket bound to another request id is rejected
    req2 = _preview(client, core_boot.current_context().owner.token("desktop_owner"),
                    pid, notes="other")
    req3 = _preview(client, core_boot.current_context().owner.token("desktop_owner"),
                    pid, notes="third")
    c3 = client.post(f"/api/v1/tools/requests/{req3['request_id']}/confirm",
                     json={"decision": "approve"},
                     headers={"X-LitHub-UI-Session": session})
    tok3 = c3.json()["execution_token"]
    wrong = client.post(f"/api/v1/tools/requests/{req2['request_id']}/execute",
                        json={"execution_token": tok3})
    assert wrong.status_code == 409  # pending/not confirmed


def test_request_expiry_and_approved_ticket_expiry(client):
    import lithub.main as m
    ctx = core_boot.current_context()
    pid = _paper(m, "conf/exp", title="Expiry paper")
    req = _preview(client, ctx.owner.token("desktop_owner"), pid, notes="exp")
    r = client.post("/api/v1/tools/requests/" + req["request_id"] + "/confirm",
                    json={"decision": "approve"},
                    headers={"X-LitHub-UI-Session": _ui(client)})
    assert r.status_code == 200
    tok = r.json()["execution_token"]
    with m.db.tx() as c:
        c.execute("UPDATE tool_requests SET expires_at=? WHERE request_id=?",
                  ("2000-01-01T00:00:00+00:00", req["request_id"]))
    ex = client.post(f"/api/v1/tools/requests/{req['request_id']}/execute",
                     json={"execution_token": tok})
    assert ex.status_code == 409 and ex.json()["error"]["code"] == "request_expired"
    row = m.db._conn.execute(
        "SELECT status, execution_token_hash FROM tool_requests WHERE request_id=?",
        (req["request_id"],)).fetchone()
    assert row["status"] == "expired" and row["execution_token_hash"] is None
    # pending request expiration
    req2 = _preview(client, ctx.owner.token("desktop_owner"), pid, notes="exp2")
    with m.db.tx() as c:
        c.execute("UPDATE tool_requests SET expires_at=? WHERE request_id=?",
                  ("2000-01-01T00:00:00+00:00", req2["request_id"]))
    r2 = client.post(f"/api/v1/tools/requests/{req2['request_id']}/confirm",
                     json={"decision": "approve"},
                     headers={"X-LitHub-UI-Session": _ui(client)})
    assert r2.status_code == 409 and r2.json()["error"]["code"] == "request_expired"
    # spoofed body fields are ignored: still needs a real UI session / source
    req3 = _preview(client, ctx.owner.token("desktop_owner"), pid, notes="spoof")
    r3 = client.post(f"/api/v1/tools/requests/{req3['request_id']}/confirm",
                     json={"decision": "approve",
                           "caller_id": "owner_desktop_spoof",
                           "confirmation_source": "api-headless",
                           "credential_type": "desktop_owner"})
    assert r3.status_code == 403 and r3.json()["error"]["code"] == "ui_session_required"
    r4 = client.post(f"/api/v1/tools/requests/{req3['request_id']}/confirm",
                     json={"decision": "approve",
                           "confirmation_source": "api-headless",
                           "credential_type": "external_client"},
                     headers={"X-LitHub-UI-Session": _ui(client)})
    assert r4.status_code == 200
    assert r4.json()["confirmation_source"] == "local-ui"
    assert r4.json()["confirmed_by"] == ctx.owner.client_id("desktop_owner")


def test_request_idempotency_reuses_same_key_and_conflicts_on_args(client):
    import lithub.main as m
    ctx = core_boot.current_context()
    pid = _paper(m, "conf/idem", title="Idem paper")
    tok = ctx.owner.token("desktop_owner")
    r1 = client.post("/api/v1/tools/update_metadata/call",
                     json={"arguments": {"paper_id": pid,
                                         "fields": {"notes": "one"}},
                           "idempotency_key": "tool-idem-1"})
    assert r1.status_code == 200
    r2 = client.post("/api/v1/tools/update_metadata/call",
                     json={"arguments": {"paper_id": pid,
                                         "fields": {"notes": "one"}},
                           "idempotency_key": "tool-idem-1"})
    assert r2.status_code == 200
    assert r2.json()["request_id"] == r1.json()["request_id"]
    assert r2.json()["reused"] is True
    assert m.db._conn.execute(
        "SELECT COUNT(*) FROM tool_requests WHERE idempotency_key='tool-idem-1'"
    ).fetchone()[0] == 1
    r3 = client.post("/api/v1/tools/update_metadata/call",
                     json={"arguments": {"paper_id": pid,
                                         "fields": {"notes": "different"}},
                           "idempotency_key": "tool-idem-1"})
    assert r3.status_code == 409
    assert r3.json()["error"]["code"] in ("idempotency_conflict",
                                          "TOOL_IDEMPOTENCY_CONFLICT")


# --------------------------------------------------- restart / boot revocation

def _make_root(tmp_path: Path) -> Path:
    from lithub.migrations import create_v1_database, migrate_database
    root = tmp_path / "restart-root"
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    assert migrate_database(db, root=root)["ok"]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"}}), encoding="utf-8")
    return root


def test_service_restart_revokes_unfinished_requests_and_tickets(tmp_path):
    from fastapi.testclient import TestClient
    import lithub.main as m
    root = _make_root(tmp_path)
    ctx1 = core_boot.bootstrap(root, mode="write", command="r1")
    token1 = ctx1.owner.token("desktop_owner")
    pid = ctx1.db.upsert_paper("restart/p1", import_root="test")[0]
    ctx1.db.set_field(pid, "title", "Restart paper", "manual", 1.0)
    try:
        with TestClient(m.app, headers={"Authorization": f"Bearer {token1}"}) as c:
            r = c.post("/api/v1/tools/update_metadata/call", json={
                "arguments": {"paper_id": pid, "fields": {"notes": "before rest"}}})
            pending_id = r.json()["request_id"]
            r2 = c.post("/api/v1/tools/update_metadata/call", json={
                "arguments": {"paper_id": pid, "fields": {"notes": "approved rest"}}})
            approved_id = r2.json()["request_id"]
            sess = c.post("/api/v1/auth/ui-sessions").json()["token"]
            c2 = c.post(f"/api/v1/tools/requests/{approved_id}/confirm",
                        json={"decision": "approve"},
                        headers={"X-LitHub-UI-Session": sess})
            assert c2.status_code == 200
            ticket = c2.json()["execution_token"]
    finally:
        ctx1.close()
    # read-mode bootstrap must not write/revoke anything
    rctx = core_boot.bootstrap(root, mode="read", command="check", activate=False)
    try:
        statuses = {r["request_id"]: r["status"] for r in rctx.db._conn.execute(
            "SELECT request_id, status FROM tool_requests").fetchall()}
        assert statuses[pending_id] == "pending_confirmation"
        assert statuses[approved_id] == "approved"
    finally:
        rctx.close()
    # write-mode restart revokes all unfinished requests
    ctx2 = core_boot.bootstrap(root, mode="write", command="r2")
    try:
        assert ctx2.boot_id != ctx1.boot_id
        rows = {r["request_id"]: r for r in ctx2.db._conn.execute(
            "SELECT * FROM tool_requests").fetchall()}
        assert rows[pending_id]["status"] == "revoked"
        assert rows[approved_id]["status"] == "revoked"
        assert rows[approved_id]["execution_token_hash"] is None
        token2 = ctx2.owner.token("desktop_owner")
        with TestClient(m.app, headers={"Authorization": f"Bearer {token2}"}) as c:
            ex = c.post(f"/api/v1/tools/requests/{approved_id}/execute",
                        json={"execution_token": ticket})
            assert ex.status_code == 409
            assert ex.json()["error"]["code"] == "request_revoked"
            cf = c.post(f"/api/v1/tools/requests/{pending_id}/confirm",
                        json={"decision": "approve"})
            assert cf.status_code == 409
            assert cf.json()["error"]["code"] == "request_revoked"
    finally:
        ctx2.close()


# ------------------------------------------------------- audit/log redaction

def test_tokens_never_logged_or_stored_and_invocations_append_only(client, caplog):
    import lithub.main as m
    from lithub.logging_utils import redact
    pid = _paper(m, "conf/log", title="Log paper")
    with caplog.at_level(logging.DEBUG):
        r = client.post("/api/v1/tools/update_metadata/call", json={
            "arguments": {"paper_id": pid, "fields": {"notes": "log note"}}})
        req_id = r.json()["request_id"]
        sess = _ui(client)
        c = client.post(f"/api/v1/tools/requests/{req_id}/confirm",
                        json={"decision": "approve"},
                        headers={"X-LitHub-UI-Session": sess})
        ticket = c.json()["execution_token"]
        ex = client.post(f"/api/v1/tools/requests/{req_id}/execute",
                         json={"execution_token": ticket})
        assert ex.status_code == 200
    assert ticket not in caplog.text and sess not in caplog.text
    # the execution token is shown exactly once (in the confirm response) and
    # absent from the execute response
    assert ticket not in json.dumps(ex.json(), ensure_ascii=False)
    # request/audit rows never store plaintext tokens
    dump = json.dumps([dict(r) for r in m.db._conn.execute(
        "SELECT * FROM tool_requests").fetchall()] +
        [dict(r) for r in m.db._conn.execute(
            "SELECT * FROM tool_invocations").fetchall()],
        ensure_ascii=False, default=str)
    assert ticket not in dump and sess not in dump
    # redaction covers the new token kinds and key/value forms
    for s in (f"X-LitHub-UI-Session: {sess}",
              f"X-LitHub-CLI-TTY: lh_cli_{'A'*40}",
              f"execution_token={ticket}",
              f'{{"execution_token": "{ticket}"}}'):
        red = redact(s)
        assert ticket not in red and sess not in red and "lh_cli_" + "A" * 40 not in red
        assert "***" in red
    # tool_invocations append-only: UPDATE/DELETE rejected at the DB layer
    inv_id = m.db._conn.execute(
        "SELECT invocation_id FROM tool_invocations WHERE request_id=?",
        (req_id,)).fetchone()[0]
    with pytest.raises(sqlite3.DatabaseError):
        with m.db.tx() as cc:
            cc.execute("UPDATE tool_invocations SET outcome='failed' "
                       "WHERE invocation_id=?", (inv_id,))
    with pytest.raises(sqlite3.DatabaseError):
        with m.db.tx() as cc:
            cc.execute("DELETE FROM tool_invocations WHERE invocation_id=?",
                       (inv_id,))


# ------------------------------------------------------------ app api client

def test_app_client_lazy_ui_session_only_on_confirmation_and_same_origin():
    import httpx
    from lithub.app.api import Client
    seen = []
    calls = {"sessions": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path,
                     dict(request.headers)))
        if request.url.path == "/api/v1/auth/ui-sessions":
            calls["sessions"] += 1
            return httpx.Response(200, json={"token": "lh_ui_session1",
                                             "expires_at": "x"})
        if request.url.path.endswith("/confirm"):
            assert request.headers.get("x-lithub-ui-session") == "lh_ui_session1"
            return httpx.Response(200, json={"status": "approved",
                                             "execution_token": "lh_tkt_" + "T" * 30})
        if request.url.path.endswith("/execute"):
            return httpx.Response(200, json={"status": "executed",
                                             "result": {"ok": True}})
        return httpx.Response(200, json=[])

    c = Client("http://127.0.0.1:8765", token="lh_owner_token_value_123456",
               transport=httpx.MockTransport(handler))
    try:
        # normal request never triggers a UI session handshake/header
        c.get("/api/v1/papers")
        assert calls["sessions"] == 0
        assert "x-lithub-ui-session" not in seen[-1][2]
        # confirm lazily handshakes once and sends the session header
        out = c.confirm_and_execute_tool("tr_1")
        assert calls["sessions"] == 1
        assert out["status"] == "executed"
        assert out["confirmation"]["status"] == "approved"
        confirm_req = next(x for x in seen if x[1].endswith("/confirm"))
        assert confirm_req[2].get("x-lithub-ui-session") == "lh_ui_session1"
        # second confirmation reuses the cached session (no extra handshake)
        c.confirm_tool_request("tr_2")
        assert calls["sessions"] == 1
        # extra headers are never sent to a non-base origin
        c.request("GET", "http://evil.invalid/x",
                  extra_headers={"X-LitHub-UI-Session": "secret"})
        evil = seen[-1]
        assert "x-lithub-ui-session" not in evil[2]
        assert "authorization" not in evil[2]
    finally:
        c.close()
