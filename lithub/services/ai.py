"""AI service helpers shared by API routes and the AI tool layer."""
from __future__ import annotations

from . import assets as assets_service


def make_provider(cfg):
    """Build the configured AiProvider (same defaults as the existing routes)."""
    from ..connectors import ai as ai_mod
    provider_name = cfg.get("connectors.ai.provider", "openai")
    base = cfg.get("connectors.ai.base_url")
    if base is None:
        base = ("http://127.0.0.1:11434/v1" if provider_name == "ollama"
                else "https://open.bigmodel.cn/api/paas/v4")
    return ai_mod.AiProvider(
        base,
        cfg.resolve_data_path(cfg.get("connectors.ai.api_key_file",
                                      "secrets/ai_api_key.txt")),
        cfg.get("connectors.ai.model", "glm-4-flash"),
        provider=provider_name)


def kb_ask(cfg, db, question: str, *, max_sources: int = 5) -> dict:
    """Knowledge-base Q&A: FTS top-N retrieval over all indexed markdown,
    then one AI call with the snippets (identical to /api/ai/kb/ask)."""
    from ..connectors import ai as ai_mod
    q = (question or "").strip()
    ids = db.search(q)[: max(1, int(max_sources))]
    snippets = []
    for pid in ids:
        row = db.paper_row(pid)
        if not row:
            continue
        try:
            p, _f = assets_service.resolve_file(cfg, db, pid, "md")
            md = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            md = row.get("abstract") or ""
        snippets.append({
            "title": row["title"] or row["folder"],
            "folder": row["folder"],
            "snippet": md[:ai_mod.MAX_SNIPPET_CHARS].strip()
            or "(无正文,仅元数据)",
        })
    if not snippets:
        return {"status": "no_sources",
                "detail": "知识库全文检索未命中任何文献,无法回答;"
                          "可尝试更换关键词"}
    provider = make_provider(cfg)
    system, user = ai_mod.build_kb_ask_prompt(snippets, q)
    result = ai_mod.run_and_record(db, provider, None, "kb_ask", system, user,
                                  max_tokens=1536)
    result["sources"] = [{"title": s["title"], "folder": s["folder"]}
                         for s in snippets]
    result["question"] = q
    return result
