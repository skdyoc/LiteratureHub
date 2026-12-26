"""API v1 router (dual mounted at /api/v1 + legacy /api), unified errors,
legacy Deprecation/Sunset headers, OpenAPI, multipart/FileResponse (2.0-b1).
"""
from __future__ import annotations

import logging
import re
from pathlib import Path

import pytest


def _envelope(resp) -> dict:
    body = resp.json()
    assert set(body) == {"error"}, body
    err = body["error"]
    assert set(err) == {"code", "message", "details"}, err
    assert isinstance(err["code"], str) and err["code"]
    assert isinstance(err["message"], str)
    return err


def test_openapi_has_only_v1_paths_and_router_is_included_twice(client):
    import lithub.main as m
    src = Path(m.__file__).read_text(encoding="utf-8")
    # exactly one router; no routes left on the app via decorators
    assert "@app.get(" not in src and "@app.post(" not in src
    assert "@app.patch(" not in src and "@app.delete(" not in src
    assert "@app.put(" not in src
    assert src.count("include_router(v1_router") == 2
    assert 'prefix="/api/v1"' in src and 'prefix="/api"' in src

    schema = m.app.openapi()
    paths = sorted(schema["paths"])
    assert len(paths) >= 70
    assert all(p.startswith("/api/v1/") for p in paths), [p for p in paths if not p.startswith("/api/v1/")]
    for p in ("/api/v1/health", "/api/v1/version", "/api/v1/clients",
              "/api/v1/papers", "/api/v1/papers/{paper_id}",
              "/api/v1/settings", "/api/v1/acquire/chains",
              "/api/v1/merge/undo/{merge_log_id}",
              "/api/v1/merge/{keep_id}/{drop_id}"):
        assert p in paths, p
    assert "/proxy.pac" not in paths
    assert "/" not in paths
    assert not any(p.startswith("/api/") and not p.startswith("/api/v1/")
                   for p in paths)


def test_legacy_and_v1_share_the_same_handlers_and_responses(client):
    pairs = ["/api/stats", "/api/papers", "/api/settings", "/api/acquire/chains",
             "/api/jobs", "/api/usage", "/api/ai/status", "/api/groups"]
    for legacy in pairs:
        v1 = "/api/v1" + legacy[len("/api"):]
        r1 = client.get(legacy)
        r2 = client.get(v1)
        assert r1.status_code == r2.status_code == 200, (legacy, r1.text, r2.text)
        assert r1.json() == r2.json(), legacy
    r1 = client.post("/api/groups", json={"name": "L-group"})
    r2 = client.post("/api/v1/groups", json={"name": "V1-group"})
    assert r1.status_code == r2.status_code == 200
    assert {k: r1.json()[k] for k in ("kind", "criteria")} == {
        k: r2.json()[k] for k in ("kind", "criteria")}
    assert set(r1.json()) == set(r2.json())


def test_legacy_responses_carry_deprecation_sunset_link_and_v1_does_not(client):
    r = client.get("/api/stats")
    assert r.status_code == 200
    assert r.headers["Deprecation"].startswith("@")
    assert re.match(r"^[A-Z][a-z]{2}, \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2} GMT$",
                    r.headers["Sunset"])
    assert r.headers["Link"] == '</api/v1/stats>; rel="successor-version"'
    v1 = client.get("/api/v1/stats")
    assert v1.status_code == 200
    for h in ("Deprecation", "Sunset", "Link"):
        assert h not in v1.headers, h
    # legacy mutations and path-param routes get the same headers
    r = client.post("/api/groups", json={"name": "legacy-dep"})
    assert r.status_code == 200 and r.headers.get("Deprecation")
    gid = r.json()["group_id"]
    r = client.delete(f"/api/groups/{gid}")
    assert r.status_code == 200 and r.headers.get("Link") == \
        f'</api/v1/groups/{gid}>; rel="successor-version"'
    # legacy 404 / 405 / 401 also carry them; v1 ones do not
    r = client.get("/api/no-such-route")
    assert r.status_code == 404 and r.headers.get("Deprecation")
    r = client.delete("/api/stats")
    assert r.status_code == 405 and r.headers.get("Sunset")
    assert r.headers.get("allow") and "GET" in r.headers["allow"]
    v404 = client.get("/api/v1/no-such-route")
    assert v404.status_code == 404
    assert "Deprecation" not in v404.headers and "Sunset" not in v404.headers
    v405 = client.delete("/api/v1/stats")
    assert v405.status_code == 405
    assert "allow" in v405.headers and "GET" in v405.headers["allow"]
    assert "Deprecation" not in v405.headers


def test_legacy_calls_are_logged_without_token_or_query_string(client, caplog):
    token = client.headers.get("Authorization", "").split()[-1]
    assert token.startswith("lh_")
    with caplog.at_level(logging.INFO, logger="lithub.api.legacy"):
        r = client.get("/api/papers?query=topsecretquery&mode=word")
        assert r.status_code == 200
    line = [rec.getMessage() for rec in caplog.records
            if rec.name == "lithub.api.legacy" and "legacy_api" in rec.getMessage()]
    assert line, caplog.text
    text = "\n".join(line)
    assert "method=GET" in text and "path=/api/papers" in text and "status=200" in text
    assert "client_id=owner_desktop_" in text
    assert token not in text and "topsecretquery" not in text and "Bearer" not in text
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="lithub.api.legacy"):
        assert client.get("/api/v1/papers?query=topsecretquery").status_code == 200
    assert not [rec for rec in caplog.records if "legacy_api" in rec.getMessage()]


def test_unified_error_envelopes_for_404_405_422_and_business_errors(client):
    for path in ("/api/v1/papers/999999", "/api/papers/999999"):
        r = client.get(path)
        assert r.status_code == 404
        err = _envelope(r)
        assert err["code"] == "not_found" and "999999" in err["message"]
    # validation error: details are sanitized (loc/msg/type only, no raw input)
    r = client.get("/api/v1/papers", params={"mode": "bad<script>alert(1)</script>"})
    assert r.status_code == 422
    err = _envelope(r)
    assert err["code"] == "validation_error"
    assert isinstance(err["details"], list) and err["details"]
    for d in err["details"]:
        assert set(d) == {"loc", "msg", "type"}
    assert "alert" not in str(err["details"])
    # 405 with Allow header, unified envelope
    r = client.post("/api/v1/stats", json={})
    assert r.status_code == 405
    err = _envelope(r)
    assert err["code"] == "method_not_allowed" and r.headers.get("allow")
    # invalid JSON body -> validation envelope
    r = client.post("/api/v1/groups", content=b"{not json",
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 422
    assert _envelope(r)["code"] == "validation_error"
    # business error: asset idempotency conflict -> 409 code + class in message
    files = {"files": ("conflict.pdf", b"%PDF-1.4 first payload", "application/pdf")}
    r1 = client.post("/api/v1/import/pdf?enrich=false&operation_key=K1", files=files)
    assert r1.status_code == 200, r1.text
    r2 = client.post("/api/v1/import/pdf?enrich=false&operation_key=K1",
                     files={"files": ("conflict.pdf", b"%PDF-1.4 different payload",
                                      "application/pdf")})
    assert r2.status_code == 409
    err = _envelope(r2)
    assert err["code"] == "idempotency_conflict"
    assert "AssetIdempotencyConflict" in err["message"]
    # root and removed static paths are 404 envelopes, never HTML
    r = client.get("/")
    assert r.status_code == 404 and _envelope(r)["code"] == "not_found"
    assert b"<html" not in r.content.lower()
    r = client.get("/static/missing-asset.js")
    assert r.status_code == 404 and _envelope(r)["code"] == "not_found"


def test_path_params_query_trailing_slash_multipart_and_file_responses(client, papers_root, tmp_path):
    r = client.post("/api/v1/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200, r.text
    rows = client.get("/api/v1/papers?sort=year_desc&has_pdf=true").json()
    assert len(rows) == 3 and rows == sorted(rows, key=lambda x: x["year"] or 0, reverse=True)
    assert client.get("/api/v1/papers?has_pdf=false").json() == []
    # path parameter + query
    pid = next(p["id"] for p in rows if "Test_catalyst" in p["folder"])
    detail = client.get(f"/api/v1/papers/{pid}").json()
    assert detail["id"] == pid and detail["files"]
    # trailing slash: redirect to the canonical no-slash path (auth preserved)
    r = client.get("/api/v1/stats/", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"].endswith("/api/v1/stats")
    assert client.get("/api/v1/stats/").status_code == 200
    r = client.get("/api/stats/", follow_redirects=False)
    assert r.status_code in (307, 308) and r.headers.get("Deprecation")
    assert client.get("/api/stats/").status_code == 200
    # FileResponse endpoints
    r = client.get(f"/api/v1/papers/{pid}/pdf")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
    assert "inline" in r.headers.get("content-disposition", "")
    assert r.content.startswith(b"%PDF")
    r = client.get(f"/api/v1/papers/{pid}/images/aaa111.jpg")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    r = client.get(f"/api/v1/papers/{pid}/markdown")
    assert r.status_code == 200 and "<script" not in r.json()["html"]
    # multipart upload through v1
    pdf = b"%PDF-1.4 upload-v1 " + b"x" * 100
    r = client.post("/api/v1/import/pdf?enrich=false",
                    files={"files": ("v1-upload.pdf", pdf, "application/pdf")})
    assert r.status_code == 200, r.text
    res = r.json()["results"][0]
    assert res["status"] == "imported" and res["asset_id"] and res["sha256"]
    up_pid = res["paper_id"]
    r = client.get(f"/api/v1/papers/{up_pid}/pdf")
    assert r.status_code == 200 and r.content == pdf


def test_proxy_pac_is_public_and_independent_of_any_frontend(client, monkeypatch):
    import lithub.main as m
    assert not (Path(m.__file__).resolve().parents[1] / "web").exists()
    sentinel = "function FindProxyForURL(url, host) { return 'DIRECT'; }"
    monkeypatch.setattr(m.proxy_mod, "pac_text", lambda cfg: sentinel)
    r = client.get("/proxy.pac")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/x-ns-proxy-autoconfig")
    assert r.text == sentinel
    assert r.headers.get("Deprecation") is None
    # still works without auth (public, like health/version)
    from fastapi.testclient import TestClient
    with TestClient(m.app) as c:
        assert c.get("/proxy.pac").status_code == 200
    schema = m.app.openapi()["paths"]
    assert "/proxy.pac" not in schema


def test_unhandled_500_is_enveloped_with_legacy_headers_and_redacted_logs(
        client, monkeypatch, caplog):
    from lithub.services import papers as papers_service
    token = "lh_" + "E" * 40

    def boom(*a, **k):
        raise RuntimeError(f"kaboom Bearer {token} token={token}")

    monkeypatch.setattr(papers_service, "stats", boom)
    with caplog.at_level(logging.ERROR, logger="lithub.errors"):
        r = client.get("/api/stats")
        assert r.status_code == 500
        err = _envelope(r)
        assert err["code"] == "internal_error"
        assert token not in r.text and "kaboom" not in r.text
        assert r.headers.get("Deprecation", "").startswith("@")
        assert r.headers.get("Sunset")
        assert r.headers.get("Link") == '</api/v1/stats>; rel="successor-version"'
        r2 = client.get("/api/v1/stats")
        assert r2.status_code == 500
        assert _envelope(r2)["code"] == "internal_error"
        for h in ("Deprecation", "Sunset", "Link"):
            assert h not in r2.headers, h
    assert token not in caplog.text and "***" in caplog.text
