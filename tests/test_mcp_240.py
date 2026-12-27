"""Exercise the real stdio command alongside a temporary writable library."""
import base64
import hashlib
import io
import json
import os
import subprocess
import sys

from lithub import cli


def _request(method, **params):
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _tool(name, **arguments):
    return _request("tools/call", name=name, arguments=arguments)


def _run(root, monkeypatch, *messages):
    incoming = "\n".join(m if isinstance(m, str) else json.dumps(m) for m in messages)
    out = io.StringIO()
    with monkeypatch.context() as patch:
        patch.delenv("LITHUB_API_TOKEN", raising=False)
        patch.delenv("LITHUB_API_URL", raising=False)
        patch.setattr(sys, "stdin", io.StringIO(incoming + "\n"))
        patch.setattr(sys, "stdout", out)
        assert cli.main(["mcp", "--data-root", str(root)]) == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _body(reply):
    assert not reply["result"]["isError"], reply
    return json.loads(reply["result"]["content"][0]["text"])


def test_stdio_read_only(client, tmp_path, monkeypatch):
    replies = _run(tmp_path, monkeypatch,
                   _request("initialize", protocolVersion="2025-06-18"),
                   {"jsonrpc": "2.0", "method": "notifications/initialized"},
                   _request("tools/list"), _tool("update_metadata", paper_id=1),
                   _tool("get_paper", paper_id=True), _tool("get_pdf_pages", paper_id=1,
                                                            start_page=1, end_page=11),
                   _tool("get_pdf_page_image", paper_id=1, page=2, path="not_allowed"),
                   "bad-json", "x" * 70000, _request("ping"))
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    listing = replies[1]["result"]["tools"]
    assert {t["name"] for t in listing} == {"get_paper", "search_papers", "get_fulltext",
                                            "get_pdf_page_image", "get_pdf_pages", "get_annotations"}
    assert all(t["annotations"]["readOnlyHint"] for t in listing)
    assert replies[2]["error"]["code"] == -32602
    assert all(r["result"]["isError"] for r in replies[3:6])
    assert [r["error"]["code"] for r in replies[6:8]] == [-32700, -32600]
    assert replies[8]["result"] == {}


def test_stdio_abstract_only(client, tmp_path, monkeypatch):
    import lithub.main as m
    pid, _ = m.db.upsert_paper("private/folder", import_root="test")
    m.db.set_field(pid, "title", "MCP synthetic", "manual", 1.0)
    m.db.set_field(pid, "abstract", "摘要 Bearer SECRET_VALUE", "manual", 1.0)
    m.db.reindex_fts(pid)
    replies = _run(tmp_path, monkeypatch, _tool("search_papers", query="synthetic"),
                   _tool("get_paper", paper_id=pid), _tool("get_fulltext", paper_id=pid))
    assert _body(replies[0])["items"][0]["id"] == pid
    assert _body(replies[1])["title"] == "MCP synthetic"
    assert _body(replies[2])["evidence"] == "abstract_only"
    assert "SECRET_VALUE" not in str(replies) and "private/folder" not in str(replies)


def test_stdio_pdf(client, tmp_path, monkeypatch):
    import lithub.main as m
    import pymupdf
    from lithub.services.reading import save_reading

    pid, _ = m.db.upsert_paper("pdf/temporary", import_root="test")
    with pymupdf.open() as pdf:
        for page in range(1, 3):
            pdf.new_page().insert_text((40, 50), f"Sample page {page}")
        data = pdf.tobytes()
    m._ctx_or_503().asset_store.upload(
        paper_id=pid, filename="test.pdf", kind="pdf", data=data, idempotency_key="mcp-pdf")
    digest = hashlib.sha256(data).hexdigest()
    save_reading(m.db, m.cfg, pid, {"sha256": digest, "annotation": {
        "page": 2, "kind": "text", "rect": [0, 0, 1, 1], "note": "测试批注"}})
    replies = _run(tmp_path, monkeypatch,
                   _tool("get_fulltext", paper_id=pid, kind="pdf"),
                   _tool("get_pdf_pages", paper_id=pid, start_page=1, end_page=2),
                   _tool("get_pdf_page_image", paper_id=pid, page=2, max_side=512),
                   _tool("get_annotations", paper_id=pid, page=2),
                   _tool("get_pdf_pages", paper_id=pid, start_page=3))
    assert _body(replies[0])["source"]["pages"] == [1, 2]
    page = _body(replies[1])["pages"][1]
    assert "Sample page 2" in page["text"]
    assert _body(replies[2])["citation"] == page["citation"]
    image = replies[2]["result"]["content"][1]
    assert base64.b64decode(image["data"]).startswith(b"\xff\xd8")
    ann = _body(replies[3])["annotations"][0]
    assert ann["note"] == "测试批注"
    assert ann["citation"] == {"paper_id": pid, "sha256": digest, "page": 2}
    assert replies[4]["result"]["isError"]


def test_stdio_subprocess(client, tmp_path):
    env = os.environ.copy()
    for key in ("LITHUB_API_URL", "LITHUB_API_TOKEN"):
        env.pop(key, None)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "lithub", "mcp", "--data-root", str(tmp_path)],
        input=(json.dumps(_tool("search_papers", query="温度"), ensure_ascii=False) + "\n").encode(),
        capture_output=True, timeout=30, env=env)
    assert proc.returncode == 0, proc.stderr
    assert len(proc.stdout.splitlines()) == 1
    assert _body(json.loads(proc.stdout))["count"] == 0
