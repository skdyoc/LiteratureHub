"""API authentication, scopes, client management, DPAPI owner credentials,
log redaction and recovery semantics (2.0-b1).  Temporary databases only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import socket
import sqlite3
from pathlib import Path

import pytest

from lithub.core import bootstrap as core_boot
from lithub.core.lock import LockHeldError, acquire_write_lease, lock_path_for
from lithub.auth import clients as clients_mod
from lithub.auth import owner as owner_mod


def _noauth_client():
    from fastapi.testclient import TestClient
    import lithub.main as m
    return TestClient(m.app)


def _owner_token() -> str:
    ctx = core_boot.current_context()
    return ctx.owner.token("desktop_owner")


def _make_root(tmp_path: Path, name: str = "auth-root") -> tuple[Path, Path]:
    from lithub.migrations import create_v1_database, migrate_database
    root = tmp_path / name
    (root / "config").mkdir(parents=True)
    db = root / "data" / "library.db"
    db.parent.mkdir(parents=True)
    create_v1_database(db)
    assert migrate_database(db, root=root)["ok"]
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (root / "config" / "config.local.json").write_text(
        json.dumps({"database": {"path": "data/library.db"},
                    "app": {"port": port}}), encoding="utf-8")
    return root, db


# ---------------------------------------------------------------- public/auth

def test_public_endpoints_and_auth_required_envelope(client):
    import lithub.main as m
    with _noauth_client() as c:
        r = c.get("/api/v1/health")
        assert r.status_code == 200 and r.json()["status"] == "ok"
        r = c.get("/api/v1/version")
        assert r.status_code == 200
        body = r.json()
        assert set(body) >= {"product", "api", "schema", "config", "protocol"}
        assert body["api"] == "1" and body["schema"] == 2 and body["config"] == 1
        # only GET is public on the two health/version endpoints
        for path in ("/api/v1/health", "/api/v1/version"):
            rp = c.post(path)
            assert rp.status_code == 401, (path, rp.status_code, rp.text)
            assert rp.json()["error"]["code"] == "auth_required"
            assert rp.headers.get("www-authenticate") == "Bearer"
        # /proxy.pac is not under /api and stays public
        r = c.get("/proxy.pac")
        assert r.status_code == 200 and "FindProxyForURL" in r.text
        # legacy /api/version is NOT public
        r = c.get("/api/version")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "auth_required"
        assert r.headers.get("www-authenticate") == "Bearer"
        assert r.headers.get("Deprecation") and r.headers.get("Sunset")
        for path in ("/api/v1/papers", "/api/v1/stats", "/api/v1/settings",
                     "/api/stats", "/api/papers"):
            r = c.get(path)
            assert r.status_code == 401, path
            assert r.json()["error"]["code"] == "auth_required"
            assert r.headers.get("www-authenticate") == "Bearer"
        # malformed / wrong tokens -> 401 invalid_token (and legacy headers)
        for hdr in ("Token abc", "Bearer", "Bearer lh_wrongwrongwrongwrong"):
            r = c.get("/api/v1/stats", headers={"Authorization": hdr})
            assert r.status_code == 401
            assert r.json()["error"]["code"] in ("auth_required", "invalid_token")
            assert r.json()["error"]["message"]
        r = c.get("/api/stats", headers={"Authorization": "Bearer lh_bad"})
        assert r.status_code == 401 and r.headers.get("Deprecation")
        # the client fixture's owner token works on both prefixes
        assert client.get("/api/v1/stats").status_code == 200
        assert client.get("/api/stats").status_code == 200


def test_owner_credentials_are_dpapi_protected_and_db_stores_only_hashes(client):
    import lithub.main as m
    root = Path(m.cfg.root)
    path = owner_mod.credential_path(root)
    assert path.is_file()
    raw = path.read_text(encoding="utf-8")
    env = json.loads(raw)
    assert env["version"] == 1 and env["protection"] == "dpapi"
    assert "ciphertext" in env and "clients" not in env
    cred = owner_mod.load_owner_credentials(root)
    d_tok = cred.token("desktop_owner")
    c_tok = cred.token("cli_owner")
    for tok in (d_tok, c_tok):
        assert tok.startswith("lh_") and len(tok) >= 30
        assert tok not in raw                       # no plaintext token on disk
    db_bytes = Path(m.cfg.db_path()).read_bytes()
    assert d_tok.encode() not in db_bytes and c_tok.encode() not in db_bytes
    rows = m.db._conn.execute(
        "SELECT client_id, credential_type, token_hash, scopes, revoked_at "
        "FROM api_clients ORDER BY credential_type").fetchall()
    assert {r["credential_type"] for r in rows} == {"desktop_owner", "cli_owner"}
    by_role = {r["credential_type"]: r for r in rows}
    assert by_role["desktop_owner"]["token_hash"] == hashlib.sha256(d_tok.encode()).hexdigest()
    assert by_role["cli_owner"]["token_hash"] == hashlib.sha256(c_tok.encode()).hexdigest()
    assert by_role["desktop_owner"]["client_id"] == cred.client_id("desktop_owner")
    assert "admin" in json.loads(by_role["desktop_owner"]["scopes"])
    assert by_role["desktop_owner"]["revoked_at"] is None
    # the API never returns owner tokens
    r = client.get("/api/v1/clients")
    assert r.status_code == 200
    text = json.dumps(r.json(), ensure_ascii=False)
    assert d_tok not in text and c_tok not in text and "token_hash" not in text


# ---------------------------------------------------------------- clients

def test_client_lifecycle_token_once_scopes_revoke_rotate(client):
    import lithub.main as m
    owner = client
    r = owner.post("/api/v1/clients", json={
        "name": "ext-reader", "scopes": ["read"],
        "credential_type": "desktop_owner", "caller_id": "spoofed"})
    assert r.status_code == 200, r.text
    row = r.json()
    tok = row["token"]
    cid = row["client_id"]
    assert tok.startswith("lh_") and row["credential_type"] == "external_client"
    assert row["scopes"] == ["read"] and row["name"] == "ext-reader"
    # token shown once: list and DB only expose/hold the hash
    listed = owner.get("/api/v1/clients").json()
    text = json.dumps(listed, ensure_ascii=False)
    assert tok not in text and "token_hash" not in text
    assert any(c["client_id"] == cid and c["credential_type"] == "external_client"
               for c in listed["clients"])
    dbhash = m.db._conn.execute(
        "SELECT token_hash FROM api_clients WHERE client_id=?", (cid,)).fetchone()[0]
    assert dbhash == hashlib.sha256(tok.encode()).hexdigest()

    rh = {"Authorization": f"Bearer {tok}"}
    # read scope: GET allowed, mutations and client management refused 403
    assert owner.get("/api/v1/papers", headers=rh).status_code == 200
    assert owner.get("/api/papers", headers=rh).status_code == 200
    r = owner.post("/api/v1/groups", headers=rh, json={"name": "g"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"
    r = owner.get("/api/v1/clients", headers=rh)
    assert r.status_code == 403 and r.json()["error"]["code"] == "insufficient_scope"
    r = owner.post("/api/v1/clients", headers=rh, json={"name": "x"})
    assert r.status_code == 403
    # a filename containing "clients" is NOT the client-management endpoint
    for path in ("/api/v1/papers/1/images/clients.jpg",
                 "/api/papers/1/images/clients.jpg"):
        rr = owner.get(path, headers=rh)
        assert rr.status_code == 404, (path, rr.status_code, rr.text)
        assert rr.json()["error"]["code"] != "insufficient_scope"

    # revoke -> old token invalid; idempotent; not found -> 404
    r = owner.post(f"/api/v1/clients/{cid}/revoke")
    assert r.status_code == 200 and r.json()["revoked_at"]
    r = owner.post(f"/api/v1/clients/{cid}/revoke")
    assert r.status_code == 200
    r = owner.get("/api/v1/stats", headers=rh)
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_token"
    r = owner.post("/api/v1/clients/nope/revoke")
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"

    # rotate a fresh client: old token dies immediately, new token works
    r2 = owner.post("/api/v1/clients", json={"name": "ext-admin",
                                             "scopes": ["admin", "read"]})
    c2 = r2.json()
    r3 = owner.post(f"/api/v1/clients/{c2['client_id']}/rotate")
    assert r3.status_code == 200
    new_tok = r3.json()["token"]
    assert new_tok != c2["token"]
    assert owner.get("/api/v1/stats", headers={
        "Authorization": f"Bearer {c2['token']}"}).status_code == 401
    assert owner.get("/api/v1/stats", headers={
        "Authorization": f"Bearer {new_tok}"}).status_code == 200
    # admin external client may mutate business routes but still not manage clients
    r4 = owner.post("/api/v1/groups", headers={"Authorization": f"Bearer {new_tok}"},
                    json={"name": "admin-made"})
    assert r4.status_code == 200
    r5 = owner.get("/api/v1/clients", headers={"Authorization": f"Bearer {new_tok}"})
    assert r5.status_code == 403
    # rotating a revoked client is a 409
    owner.post(f"/api/v1/clients/{cid}/revoke")
    r = owner.post(f"/api/v1/clients/{cid}/rotate")
    assert r.status_code == 409

    # owner rows cannot be revoked/rotated through the generic client API
    owner_row = m.db._conn.execute(
        "SELECT client_id FROM api_clients WHERE credential_type='cli_owner'").fetchone()[0]
    r = owner.post(f"/api/v1/clients/{owner_row}/revoke")
    assert r.status_code == 409 and r.json()["error"]["code"] == "owner_credential"
    r = owner.post(f"/api/v1/clients/{owner_row}/rotate")
    assert r.status_code == 409

    # invalid scope input is rejected before creating anything
    r = owner.post("/api/v1/clients", json={"name": "bad", "scopes": ["root"]})
    assert r.status_code in (409, 422) and "error" in r.json()


def test_logs_never_contain_plaintext_tokens(client, caplog):
    token = _owner_token()
    secret = "lh_" + "Z" * 40
    from lithub.logging_utils import redact
    assert secret not in redact(f"Authorization: Bearer {secret}")
    assert "Bearer ***" in redact("Authorization: Bearer abc.def.ghi")
    with caplog.at_level(logging.INFO, logger="lithub.api.legacy"):
        r = client.get("/api/stats", headers={"Authorization": f"Bearer {secret}"})
        assert r.status_code == 401
        with _noauth_client() as c:
            c.get("/api/v1/clients", headers={"Authorization": f"Bearer {secret}"})
    text = caplog.text
    assert secret not in text and token not in text
    assert "legacy_api" in text and "client_id=-" in text


# ---------------------------------------------------------------- owner failures

def test_missing_owner_credential_is_never_silently_rebuilt(tmp_path):
    root, db_path = _make_root(tmp_path)
    ctx = core_boot.bootstrap(root, mode="write", command="setup")
    old_desktop = ctx.owner.token("desktop_owner")
    ctx.close()
    path = owner_mod.credential_path(root)
    assert path.is_file()
    path.unlink()                      # DB still has owner rows
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", command="second")
    assert ei.value.code == "OWNER_CREDENTIAL_LOST"
    assert "recover-owner" in str(ei.value)
    assert not path.exists()           # not silently recreated
    # read-only doctor reports the problem (owner_credential = fail)
    from lithub.doctor import run_doctor
    rep = run_doctor(root, full=False)
    oc = next(c for c in rep["checks"] if c["id"] == "owner_credential")
    assert oc["status"] == "fail" and "recover-owner" in oc["detail"]
    assert rep["ok"] is False and "owner_credential" in rep["failed"]
    # old tokens cannot authenticate through a read context either
    rctx = core_boot.bootstrap(root, mode="read", command="check", activate=False)
    try:
        from lithub.auth.clients import authenticate
        assert authenticate(rctx.db, old_desktop) is not None   # hash still in DB
        st = owner_mod.inspect_owner_credentials(rctx.cfg, rctx.db, root=root)
        assert st["status"] == "missing" and st["ok"] is False
    finally:
        rctx.close()


def test_owner_init_dpapi_failure_leaves_no_orphan_rows_and_retries_cleanly(
        tmp_path, monkeypatch):
    """Regression for 2.0-b1 round 2: a DPAPI failure during first owner
    initialization must not leave active owner rows with no credential file."""
    root, db_path = _make_root(tmp_path, "owner-dpapi-fail")
    path = owner_mod.credential_path(root)
    real_protect = owner_mod.dpapi.protect

    def dpapi_down(data, **kw):
        raise owner_mod.dpapi.DpapiUnavailable("simulated DPAPI outage")

    monkeypatch.setattr(owner_mod.dpapi, "protect", dpapi_down)
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", command="probe")
    assert ei.value.code == "OWNER_CREDENTIAL_LOST"
    assert ei.value.details["owner_status"]["status"] == "dpapi_unavailable"
    assert not path.exists()
    from lithub.core.lock import probe_lock
    assert probe_lock(root)["held"] is False

    rctx = core_boot.bootstrap(root, mode="read", command="check", activate=False)
    try:
        rows = rctx.db._conn.execute(
            "SELECT COUNT(*) FROM api_clients WHERE credential_type IN "
            "('desktop_owner','cli_owner')").fetchone()[0]
        assert rows == 0, "failed initialization left orphan owner rows"
        st = owner_mod.inspect_owner_credentials(rctx.cfg, rctx.db, root=root)
        assert st["status"] == "not_initialized"
    finally:
        rctx.close()

    # with DPAPI working again the next bootstrap initializes normally
    # (not missing_existing_owner / recover-owner)
    monkeypatch.setattr(owner_mod.dpapi, "protect", real_protect)
    ctx = core_boot.bootstrap(root, mode="write", command="retry")
    try:
        assert ctx.owner_status["status"] == "initialized"
        assert path.is_file()
        rows = ctx.db._conn.execute(
            "SELECT COUNT(*) FROM api_clients WHERE credential_type IN "
            "('desktop_owner','cli_owner')").fetchone()[0]
        assert rows == 2
    finally:
        ctx.close()


def test_owner_stale_credential_file_without_rows_reports_mismatch(tmp_path):
    """Regression for round 5: inspect_owner_credentials/doctor must not call
    a stale credential file with zero owner rows 'not_initialized'."""
    root, db_path = _make_root(tmp_path, "owner-stale-file")
    ctx = core_boot.bootstrap(root, mode="write", command="setup")
    ctx.close()
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("DELETE FROM api_clients")
        con.commit()
    finally:
        con.close()
    rctx = core_boot.bootstrap(root, mode="read", command="check", activate=False)
    try:
        st = owner_mod.inspect_owner_credentials(rctx.cfg, rctx.db, root=root)
        assert st["ok"] is False and st["status"] == "mismatch", st
        assert "recover-owner" in st["message"]
    finally:
        rctx.close()
    from lithub.doctor import run_doctor
    rep = run_doctor(root, full=False)
    oc = next(c for c in rep["checks"] if c["id"] == "owner_credential")
    assert oc["status"] == "fail" and "recover-owner" in oc["detail"], oc
    assert rep["ok"] is False and "owner_credential" in rep["failed"]
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", command="after-delete")
    assert ei.value.code == "OWNER_CREDENTIAL_LOST"
    assert ei.value.details["owner_status"]["status"] == "mismatch"


def test_missing_api_clients_table_reports_schema_migration_not_owner_loss(
        tmp_path):
    root, db_path = _make_root(tmp_path, "owner-no-api-clients")
    con = sqlite3.connect(str(db_path))
    try:
        con.execute("DROP TABLE api_clients")
        con.commit()
    finally:
        con.close()
    with pytest.raises(core_boot.BootstrapError) as ei:
        core_boot.bootstrap(root, mode="write", command="probe-no-clients")
    assert ei.value.code == "SCHEMA_MIGRATION_REQUIRED"
    assert ei.value.code != "OWNER_CREDENTIAL_LOST"
    assert ei.value.status_code == 409
    assert "migrate" in str(ei.value)
    assert ei.value.details["owner_status"]["status"] == "schema_missing"
    from lithub.core.lock import probe_lock
    assert probe_lock(root)["held"] is False


def test_recover_owner_requires_no_service_tty_and_confirmation(tmp_path):
    root, db_path = _make_root(tmp_path)
    ctx = core_boot.bootstrap(root, mode="write", command="setup")
    old_desktop = ctx.owner.token("desktop_owner")
    old_cli = ctx.owner.token("cli_owner")
    ctx.close()
    path = owner_mod.credential_path(root)
    orig = path.read_bytes()

    # service running -> refused
    res = owner_mod.recover_owner(root, db_path=db_path, is_tty=True,
                                  service_alive=True,
                                  input_fn=lambda p: "recover-owner")
    assert res["ok"] is False and res["reason"] == "service_running"
    # live write lock -> refused
    lease = acquire_write_lease(root, db_path, app_version="pytest")
    try:
        res = owner_mod.recover_owner(root, db_path=db_path, is_tty=True,
                                      input_fn=lambda p: "recover-owner")
        assert res["ok"] is False and res["reason"] == "lock_held"
    finally:
        lease.release()
    # non-tty -> refused without prompting
    res = owner_mod.recover_owner(root, db_path=db_path, is_tty=False,
                                  input_fn=lambda p: pytest.fail("must not prompt"))
    assert res["ok"] is False and res["reason"] == "not_a_tty"
    # wrong confirmation -> refused, file untouched
    res = owner_mod.recover_owner(root, db_path=db_path, is_tty=True,
                                  input_fn=lambda p: "yes")
    assert res["ok"] is False and res["reason"] == "not_confirmed"
    assert path.read_bytes() == orig

    # explicit TTY confirmation recovers: old token revoked, backup kept, new works
    out: list[str] = []
    res = owner_mod.recover_owner(root, db_path=db_path, is_tty=True,
                                  input_fn=lambda p: "recover-owner",
                                  output_fn=out.append, app_version="pytest")
    assert res["ok"] is True and res["status"] == "recovered", res
    assert res["backup_file"] and Path(res["backup_file"]).is_file()
    assert "recover-owner" in "".join(out)
    assert old_desktop not in json.dumps(res) and old_cli not in json.dumps(res)
    # old tokens invalid, new credential file/mapping works
    rctx = core_boot.bootstrap(root, mode="read", command="verify", activate=False)
    try:
        from lithub.auth.clients import authenticate
        assert authenticate(rctx.db, old_desktop) is None
        assert authenticate(rctx.db, old_cli) is None
        st = owner_mod.inspect_owner_credentials(rctx.cfg, rctx.db, root=root)
        assert st["ok"] is True and st["status"] == "ready"
        cred = owner_mod.load_owner_credentials(root)
        assert authenticate(rctx.db, cred.token("desktop_owner"))["credential_type"] == "desktop_owner"
        assert authenticate(rctx.db, cred.token("cli_owner"))["credential_type"] == "cli_owner"
    finally:
        rctx.close()
    # a fresh write bootstrap now reuses the new credentials
    ctx2 = core_boot.bootstrap(root, mode="write", command="after-recovery")
    try:
        assert ctx2.owner_status["status"] == "ready"
    finally:
        ctx2.close()


def test_log_redaction_covers_child_loggers_handlers_and_tracebacks(caplog):
    """Regression for the 2.0-b1 acceptance gap: logger-object filters alone
    do not see child logger propagation and exc_info text was not sanitized."""
    import io
    from lithub.logging_utils import install_log_redaction
    install_log_redaction()
    token = "lh_" + "Q" * 40
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    child = logging.getLogger("lithub.errors")
    old_level = child.level
    child.setLevel(logging.ERROR)
    child.addHandler(handler)
    try:
        with caplog.at_level(logging.ERROR, logger="lithub.errors"):
            child.error("Authorization: Bearer %s token=%s", token, token)
            try:
                raise RuntimeError(f"boom Bearer {token} token={token}")
            except RuntimeError:
                child.exception("unhandled error token=%s", token)
    finally:
        child.removeHandler(handler)
        child.setLevel(old_level)
    out = stream.getvalue()
    assert token not in out, out
    assert "***" in out and "Bearer " in out
    assert "Traceback" in out and "RuntimeError" in out
    assert token not in caplog.text
    # another arbitrary child module logger is covered too
    other = logging.getLogger("lithub.main")
    old = other.level
    other.setLevel(logging.ERROR)
    other.addHandler(handler)
    try:
        other.error("token=%s", token)
    finally:
        other.removeHandler(handler)
        other.setLevel(old)
    assert token not in stream.getvalue()


def test_log_redaction_literal_token_plus_args_on_new_child_handler():
    """Regression for round 5: a literal token in the %-template combined
    with args must be redacted even for a new propagate=False child logger
    whose StreamHandler was added AFTER install_log_redaction()."""
    import io
    from lithub.logging_utils import install_log_redaction
    install_log_redaction()
    token = "lh_" + "W" * 40
    stream = io.StringIO()
    child = logging.getLogger("lithub.probe_child_edge")
    old_level = child.level
    old_prop = child.propagate
    old_handlers = list(child.handlers)
    for h in list(child.handlers):
        child.removeHandler(h)
    child.propagate = False
    child.setLevel(logging.ERROR)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s %(message)s"))
    child.addHandler(handler)
    try:
        child.error("literal " + token + " %s", "arg")
    finally:
        child.removeHandler(handler)
        child.propagate = old_prop
        child.setLevel(old_level)
        for h in old_handlers:
            child.addHandler(h)
    out = stream.getvalue()
    assert token not in out, out
    assert "lh_*** arg" in out, out
