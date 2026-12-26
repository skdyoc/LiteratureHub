"""Phase-3 AI tests (task-order name: test_ai.py).

Hermetic: provider network layer stubbed; bookkeeping/prompt/chunk/similarity
logic runs the real code path. Real cloud/Ollama behaviour was exercised in
logs/ai_real_test.log (cloud) and is honestly reported for Ollama as
not-installed-with-guidance (unit-level simulation of a dead local server).
"""
from __future__ import annotations

import pytest

from conftest import AIP_MD, make_paper

import lithub.connectors.ai as ai_mod


@pytest.fixture()
def stub_provider(monkeypatch):
    """Replace AiProvider.chat with a deterministic offline stub."""
    captured = {}

    def fake_chat(self, system, user, max_tokens=1024):
        captured.update(system=system, user=user, max_tokens=max_tokens,
                        model=self.model, provider=self.provider)
        if getattr(fake_chat, "answer", None):
            return fake_chat.answer
        return "STUB-ANSWER"

    monkeypatch.setattr(ai_mod.AiProvider, "chat", fake_chat)
    fake_chat.captured = captured
    return fake_chat


def _import_with_md(client, papers_root):
    r = client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    assert r.status_code == 200
    return next(p["id"] for p in client.get("/api/papers").json()
                if p["folder"] == "2023_Test_catalyst_low_temperature")


def m_db():
    import lithub.main as m
    return m.db


# ---------------- provider layer (openai / ollama) ---------------------------

def test_ai_not_configured_is_honest_501(client, papers_root, monkeypatch):
    # hermetic: a real key may exist in workspace secrets/ on this machine -
    # point the config at a nonexistent key file to exercise the 501 path
    import lithub.main as m
    old = m.cfg._data["connectors"]["ai"]
    m.cfg._data["connectors"]["ai"] = {**old, "provider": "openai",
                                       "api_key_file": "secrets/_absent.txt"}
    try:
        pid = _import_with_md(client, papers_root)
        r = client.post(f"/api/ai/{pid}/summarize")
        assert r.status_code == 501, r.text
        assert "not configured" in r.json()["error"]["message"].lower()
        run = m_db()._conn.execute(
            "SELECT kind, status FROM ai_runs ORDER BY id DESC LIMIT 1").fetchone()
        assert run["kind"] == "summarize" and run["status"] == "not_configured"
        s = client.get("/api/ai/status").json()
        assert s["configured"] is False and "ai_api_key.txt" in s["note"]
    finally:
        m.cfg._data["connectors"]["ai"] = old


def test_ollama_provider_keyless_and_install_guidance(client, papers_root,
                                                       monkeypatch):
    """Ollama: no Authorization header; dead local server -> honest
    RemoteError carrying the install guidance (never a fake success).
    Uses the isolated client db (the kb-ask flow must FTS-hit real rows,
    never the developer's live library)."""
    import requests as req
    r0 = client.post("/api/import", json={"root": str(papers_root),
                                          "enrich": False})
    assert r0.status_code == 200
    seen = {}

    class FakeResp:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": "ok"}}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers)
        raise req.exceptions.ConnectionError("refused")

    monkeypatch.setattr(req, "post", fake_post)
    p = ai_mod.AiProvider(None, None, "qwen2.5:7b", provider="ollama")
    assert p.api_key is None and "11434" in p.base_url
    with pytest.raises(Exception) as ei:
        p.chat("s", "u")
    assert "Ollama" in str(ei.value) and "安装" in str(ei.value)

    # alive server: no Authorization header is sent
    def fake_post_ok(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers)
        return FakeResp()

    monkeypatch.setattr(req, "post", fake_post_ok)
    assert p.chat("s", "u") == "ok"
    assert "Authorization" not in seen["headers"]
    assert seen["url"].endswith("/chat/completions")

    # endpoint level: provider=ollama & dead server -> honest 502 + guidance
    # (question must first hit FTS so the flow reaches the provider)
    monkeypatch.setattr(req, "post", fake_post)  # back to the refusing stub
    import lithub.main as m
    old = m.cfg._data["connectors"]["ai"]
    m.cfg._data["connectors"]["ai"] = {"provider": "ollama",
                                       "base_url": "http://127.0.0.1:9/v1",
                                       "model": "x"}
    try:
        r = client.post("/api/ai/kb/ask", json={"question": "catalyst temperature"})
        assert r.status_code == 502, r.text
        assert "Ollama" in r.json()["error"]["message"] and "安装" in r.json()["error"]["message"]
    finally:
        m.cfg._data["connectors"]["ai"] = old


# ---------------- summarize: storage + abstract write-back --------------------

def test_ai_summarize_stores_output_and_records_run(client, papers_root,
                                                    stub_provider):
    pid = _import_with_md(client, papers_root)
    usage_before = m_db().api_usage_stats().get("ai", 0)
    r = client.post(f"/api/ai/{pid}/summarize")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["content"] == "STUB-ANSWER"
    assert body["prompt_version"] == ai_mod.PROMPT_VERSION
    stored = m_db().get_ai_output(pid, "summarize")
    assert stored["content"] == "STUB-ANSWER"
    run = m_db()._conn.execute(
        "SELECT * FROM ai_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert run["kind"] == "summarize" and run["status"] == "done"
    assert run["input_chars"] > 0 and run["output_chars"] == len("STUB-ANSWER")
    # api_usage service=ai (task-order requirement #6)
    assert m_db().api_usage_stats().get("ai", 0) == usage_before + 1
    # this paper already has a markdown-sourced abstract (conf 0.75) ->
    # ai (0.6) must NOT overwrite it (provenance guard, honest by design)
    d = client.get(f"/api/papers/{pid}").json()
    assert d["abstract"] and d["abstract"] != "STUB-ANSWER"
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["abstract"]["source"] == "markdown"
    # manual still cannot be overwritten either
    client.patch(f"/api/papers/{pid}", json={"abstract": "人工摘要"})
    client.post(f"/api/ai/{pid}/summarize")
    assert client.get(f"/api/papers/{pid}").json()["abstract"] == "人工摘要"
    # prompt carries the paper markdown
    assert "low-temperature" in stub_provider.captured["user"]


def test_ai_summarize_writes_abstract_when_empty(client, tmp_path, stub_provider):
    """Task-order #3: the summary lands in papers.abstract (source=ai,
    conf 0.6) when there is nothing more trustworthy to protect."""
    # own subtree: papers_root (a dependency of the client fixture) already
    # owns tmp_path/"papers" — sharing it made this test import FOUR papers
    # and depend on sort order, i.e. flaky 1-in-5
    root = tmp_path / "papers_bare"
    make_paper(root, "2021_Bare_paper", "", with_md=False)
    client.post("/api/import", json={"root": str(root), "enrich": False})
    pid = client.get("/api/papers").json()[0]["id"]
    assert client.get(f"/api/papers/{pid}").json()["abstract"] is None
    r = client.post(f"/api/ai/{pid}/summarize")
    assert r.status_code == 200 and r.json()["abstract_updated"] is True
    d = client.get(f"/api/papers/{pid}").json()
    assert d["abstract"] == "STUB-ANSWER"
    prov = {p["field"]: p for p in d["provenance"]}
    assert prov["abstract"]["source"] == "ai"
    assert prov["abstract"]["confidence"] == 0.6


def test_ai_keypoints_and_ask(client, papers_root, stub_provider):
    pid = _import_with_md(client, papers_root)
    r = client.post(f"/api/ai/{pid}/keypoints")
    assert r.status_code == 200
    assert m_db().get_ai_output(pid, "keypoints")["content"] == "STUB-ANSWER"
    r = client.post(f"/api/ai/{pid}/ask",
                    json={"question": "这篇文献的温度范围是多少?"})
    assert r.status_code == 200
    assert "温度" in stub_provider.captured["user"]
    assert isinstance(r.json().get("snippets"), list)  # citations returned
    assert m_db().get_ai_output(pid, "ask") is None
    assert client.post(f"/api/ai/{pid}/ask",
                       json={"question": ""}).status_code == 422


def test_ask_uses_question_relevant_chunks(client, tmp_path, stub_provider):
    """Q&A context = relevant chunks only, not the whole body."""
    md = ("# Introduction\n\n" + "intromarker " * 200 + "\n\n"
          "# Results\n\nThe critical operating temperature is 8100 here.\n\n"
          "# Conclusion\n\nconclusionmarker " * 1)
    root = tmp_path / "papers_chunk"   # own subtree, see papers_bare note
    make_paper(root, "2020_Chunk_paper", md)
    client.post("/api/import", json={"root": str(root), "enrich": False})
    pid = client.get("/api/papers").json()[0]["id"]
    r = client.post(f"/api/ai/{pid}/ask",
                    json={"question": "What is the critical operating temperature?"})
    assert r.status_code == 200
    user = stub_provider.captured["user"]
    assert "8100" in user                # relevant chunk included
    assert "intromarker" not in user     # irrelevant chunk excluded


def test_select_relevant_chunks_budget_and_fallback():
    md = "\n\n".join(f"# S{i}\n\n" + "x" * 2000 for i in range(10))
    chunks = ai_mod.select_relevant_chunks(md, "nothing matches", budget=4500)
    assert sum(len(c) for c in chunks) < 2000 + 2000 + 700  # budget honored
    assert ai_mod.select_relevant_chunks("", "q") == []


def test_ai_tags_parse_and_apply_flow(client, papers_root, stub_provider):
    stub_provider.answer = '["catalytic", "catalyst", "温度"]'
    pid = _import_with_md(client, papers_root)
    r = client.post(f"/api/ai/{pid}/tags")
    assert r.status_code == 200
    assert r.json()["tags"] == ["catalytic", "catalyst", "温度"]
    d = client.get(f"/api/papers/{pid}").json()
    assert d["tags"] == []  # suggestions are NOT auto-applied
    client.post(f"/api/papers/{pid}/tags", json={"name": "catalytic"})
    assert "catalytic" in client.get(f"/api/papers/{pid}").json()["tags"]
    assert ai_mod.parse_tags('```json\n["a","b"]\n```') == ["a", "b"]
    with pytest.raises(Exception):
        ai_mod.parse_tags("no array here")


def test_kb_ask_uses_fts_sources(client, papers_root, stub_provider):
    _import_with_md(client, papers_root)
    r = client.post("/api/ai/kb/ask",
                    json={"question": "catalyst operating temperature"})
    assert r.status_code == 200
    body = r.json()
    assert body["content"] == "STUB-ANSWER"
    assert any("2023_Test_catalyst" in s["folder"] for s in body["sources"])
    assert "文献" in stub_provider.captured["user"]


def test_kb_ask_no_sources_honest(client, papers_root, stub_provider):
    _import_with_md(client, papers_root)
    r = client.post("/api/ai/kb/ask",
                    json={"question": "zzznotpresentxyz query"})
    assert r.status_code == 200
    assert r.json()["status"] == "no_sources"


def test_prompt_truncation_notes_clipping():
    system, user = ai_mod.build_summary_prompt("x" * 30_000)
    assert "[注:正文过长已截断]" in user
    assert len(user) < 30_500


# ---------------- similar-paper recommendation -------------------------------

def test_similar_papers_top5_with_scores(client, papers_root):
    from conftest import make_paper
    # target carries AIP md -> its TITLE comes from markdown (0.75 beats
    # filename 0.55): "Electrochemical performance of a test catalyst ...".
    # the near-duplicate below shares that real title vocabulary.
    make_paper(papers_root, "2020_Heat_transfer_in_catalyst", AIP_MD)
    make_paper(papers_root, "2020_Electrochemical_performance_of_a_test_catalyst_revisited",
               "", with_md=False)
    make_paper(papers_root, "1999_Unrelated_cooking_recipe", "", with_md=False)
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    rows = client.get("/api/papers").json()
    target = next(p for p in rows if p["folder"].endswith("in_catalyst"))
    r = client.get(f"/api/papers/{target['id']}/similar?top=5")
    assert r.status_code == 200
    body = r.json()
    items = body["items"]
    assert 1 <= len(items) <= 5
    assert all(0 < it["score"] <= 1.0 for it in items)
    assert items[0]["score"] >= items[-1]["score"]  # sorted desc
    assert all(it["paper_id"] != target["id"] for it in items)  # self excluded
    folders = {it["folder"] for it in items}
    assert any("revisited" in f for f in folders)  # near-duplicate listed
    # the cooking paper must not appear
    assert not any("cooking" in f for f in folders)
    assert "无外部模型依赖" in body["method"]
    assert client.get("/api/papers/999999/similar").status_code == 404


# ---------------- trigram substring search -----------------------------------

def test_trigram_chinese_substring_search(client, papers_root):
    from conftest import make_paper
    make_paper(papers_root, "2018_基于遗传算法的图像分割参数优化方法_张三",
               "", with_md=False)
    client.post("/api/import", json={"root": str(papers_root), "enrich": False})
    rows = client.get("/api/papers").json()
    zh = next(p for p in rows if "张三" in p["folder"])
    client.post(f"/api/review/{zh['id']}", json=[
        {"field": "journal", "action": "edit", "value": "硕士学位论文"}])
    # substring that is NOT a standalone word: word mode misses, trigram hits
    word = client.get("/api/papers",
                      params={"query": "位论文", "mode": "word"}).json()
    sub = client.get("/api/papers",
                     params={"query": "位论文", "mode": "substring"}).json()
    assert not any(p["id"] == zh["id"] for p in word)
    assert any(p["id"] == zh["id"] for p in sub)
    # Chinese title substring
    sub2 = client.get("/api/papers",
                      params={"query": "遗传算法", "mode": "substring"}).json()
    assert any(p["id"] == zh["id"] for p in sub2)
    # English word search does not regress
    hits = client.get("/api/papers", params={"query": "catalyst"}).json()
    assert any("catalyst" in (p["title"] or "").lower() for p in hits)
    # Short terms still have content even though FTS5 has no trigram for them.
    for term in ("位论", "遗"):
        short = client.get("/api/v1/papers", params={"query": term, "mode": "substring"}).json()
        assert any(p["id"] == zh["id"] and term in p["snippet"] for p in short)
