"""Phase-3 AI connector: OpenAI-compatible + local Ollama providers.

Task-order requirements implemented here:
- provider = "openai" (base_url + api key file) OR "ollama" (local, keyless,
  OpenAI-compatible /v1 endpoint; if Ollama is not installed/running the
  error carries install guidance - honest, never mocked);
- single-paper Q&A retrieves RELEVANT chunks of that paper's markdown as
  context (not the whole body) and exposes the chunks for citation display;
- summarize results are written back by the caller via set_field
  (source="ai", configurable confidence, default 0.6 - manual still wins);
- every call is recorded: ai_runs (rich) + api_usage (service="ai");
- no secrets in code/logs/reports; NotConfigured -> honest 501 upstream.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import requests

from ..db import Database
from .base import NotConfigured, RemoteError

PROMPT_VERSION = "p3v2"
MAX_CONTEXT_CHARS = 24_000   # whole-body cap (summary/keypoints/tags/kb)
ASK_BUDGET_CHARS = 6_000     # per-paper Q&A chunk budget
MAX_SNIPPET_CHARS = 1_500    # per-paper snippet for kb retrieval
DEFAULT_AI_CONFIDENCE = 0.6  # set_field(source="ai") confidence, configurable

_SYSTEM_BASE = ("You are a careful academic-literature assistant. "
                "Answer ONLY from the provided document content. "
                "If the content is insufficient, say so explicitly.")

OLLAMA_INSTALL_GUIDE = ("Ollama 未运行或未安装:先安装 "
                        "(https://ollama.com/download),执行 ollama pull <模型> "
                        "并保持 ollama serve 在线,再重试;或在配置中改回 "
                        "provider=openai 使用云端密钥。")


class AiProvider:
    def __init__(self, base_url: str, api_key_file: Path | None, model: str,
                 provider: str = "openai", timeout: int = 120):
        self.provider = (provider or "openai").lower()
        self.model = model
        self.timeout = timeout
        if self.provider == "ollama":
            self.base_url = (base_url or "http://127.0.0.1:11434/v1").rstrip("/")
            self.api_key_file = None
            self._key = None
        elif self.provider == "deepseek":
            # Anthropic Messages format: POST {base}/v1/messages
            self.base_url = (base_url or
                             "https://api.deepseek.com/anthropic").rstrip("/")
            self.api_key_file = Path(api_key_file) if api_key_file else None
            self._key = None
        else:
            self.base_url = (base_url or
                             "https://open.bigmodel.cn/api/paas/v4").rstrip("/")
            self.api_key_file = Path(api_key_file) if api_key_file else None
            self._key: str | None = None

    @property
    def api_key(self) -> str | None:
        """None for ollama (keyless local); file-based for openai-compatible."""
        if self.provider == "ollama":
            return None
        if self._key is None:
            if not self.api_key_file or not self.api_key_file.is_file():
                raise NotConfigured(
                    "ai",
                    f"create file {self.api_key_file} containing the API key "
                    "(OpenAI-compatible provider; e.g. Zhipu open.bigmodel.cn "
                    "key) or switch connectors.ai.provider to 'ollama' for a "
                    "local keyless setup - see README")
            key = self.api_key_file.read_text(encoding="utf-8",
                                              errors="replace").strip().splitlines()[0]
            if not key:
                raise NotConfigured("ai", f"{self.api_key_file} is empty")
            self._key = key
        return self._key

    def chat(self, system: str, user: str, max_tokens: int = 1024) -> str:
        """One chat-completions call against the configured provider."""
        headers = {"Content-Type": "application/json"}
        key = self.api_key  # raises NotConfigured (openai) before any network
        if key:
            headers["Authorization"] = f"Bearer {key}"
        try:
            if self.provider == "deepseek":
                headers = {"Content-Type": "application/json",
                           "x-api-key": key,
                           "anthropic-version": "2023-06-01"}
                r = requests.post(
                    f"{self.base_url}/v1/messages",
                    headers=headers,
                    json={"model": self.model,
                          "system": system,
                          "max_tokens": max_tokens,
                          "messages": [{"role": "user", "content": user}]},
                    timeout=self.timeout)
                if r.status_code in (401, 403):
                    raise RemoteError(f"ai provider rejected the key "
                                      f"(http {r.status_code})")
                r.raise_for_status()
                data = r.json()
                content = "".join(
                    b.get("text", "") for b in data.get("content") or []
                    if b.get("type") == "text")
                if not content:
                    raise RemoteError(f"ai provider returned no content: "
                                      f"{str(data)[:200]}")
                return content
            r = requests.post(
                f"{self.base_url}/chat/completions",
                headers=headers,
                json={"model": self.model,
                      "messages": [{"role": "system", "content": system},
                                   {"role": "user", "content": user}],
                      "temperature": 0.3, "max_tokens": max_tokens},
                timeout=self.timeout)
            if r.status_code in (401, 403):
                raise RemoteError(f"ai provider rejected the key "
                                  f"(http {r.status_code})")
            r.raise_for_status()
            data = r.json()
            content = (data.get("choices") or [{}])[0].get("message", {}) \
                         .get("content", "")
            if not content:
                raise RemoteError(f"ai provider returned no content: "
                                  f"{str(data)[:200]}")
            return content
        except NotConfigured:
            raise
        except RemoteError:
            raise
        except requests.exceptions.ConnectionError as e:
            if self.provider == "ollama":
                raise RemoteError(OLLAMA_INSTALL_GUIDE) from e
            raise RemoteError(f"ai connection failed: {e}") from e
        except Exception as e:
            raise RemoteError(f"ai call failed: {type(e).__name__}: {e}") from e


# ------------------------- chunk selection for Q&A ---------------------------

def _split_chunks(md_text: str) -> list[str]:
    parts = re.split(r"\n(?=#)|\n\s*\n", (md_text or "").strip())
    return [p.strip() for p in parts if p.strip()]


def _tokens(text: str) -> set[str]:
    return {w for w in re.split(r"\W+", (text or "").lower()) if len(w) > 2}


def select_relevant_chunks(md_text: str, question: str,
                           budget: int = ASK_BUDGET_CHARS) -> list[str]:
    """Rank the paper's chunks by question-term overlap, take the best that
    fit the budget, return them in original reading order. Honest fallback:
    with no term matches the document head is used (and the caller's prompt
    still forbids inventing content)."""
    chunks = _split_chunks(md_text)
    if not chunks:
        return []
    q = _tokens(question)
    # CJK: also score on raw substring containment of question chars runs
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", question)
    scored = []
    for i, c in enumerate(chunks):
        score = len(_tokens(c) & q) if q else 0
        score += sum(2 for run in cjk_runs if run in c)
        scored.append((score, i, c))
    scored.sort(key=lambda x: (-x[0], x[1]))
    picked, total = [], 0
    for score, i, c in scored:
        if picked and (score == 0 or total >= budget):
            break
        if total + len(c) > budget and picked:
            break
        picked.append((i, c))
        total += len(c)
    if not picked:
        picked = [(0, chunks[0])]
    return [c for _i, c in sorted(picked)]


# ---------------------------- prompt builders --------------------------------

def _clip(md_text: str) -> tuple[str, bool]:
    text = (md_text or "").strip()
    if len(text) > MAX_CONTEXT_CHARS:
        return text[:MAX_CONTEXT_CHARS], True
    return text, False


def build_summary_prompt(md_text: str) -> tuple[str, str]:
    text, clipped = _clip(md_text)
    user = ("用中文为以下文献撰写结构化摘要,包含:研究背景、研究问题、方法、"
            "关键结果、结论,各 1-2 句。只依据文档内容。\n\n" + text)
    if clipped:
        user += "\n\n[注:正文过长已截断]"
    return _SYSTEM_BASE, user


def build_keypoints_prompt(md_text: str) -> tuple[str, str]:
    text, clipped = _clip(md_text)
    user = ("从以下文献中提取四组要点,输出 Markdown 小节:研究问题 / 方法 / "
            "主要结论 / 局限性。每节 1-3 条,只依据文档内容;某项文档未给出则"
            "写\"文档未明确\"。\n\n" + text)
    if clipped:
        user += "\n\n[注:正文过长已截断]"
    return _SYSTEM_BASE, user


def build_tags_prompt(md_text: str) -> tuple[str, str]:
    text, _ = _clip(md_text)
    user = ("从以下文献内容提取 3-6 个最有区分度的研究关键词(中英文均可,"
            "英文小写)。只输出一个 JSON 字符串数组,不要其他文字。\n\n" + text)
    return _SYSTEM_BASE, user


def build_ask_prompt(chunks: list[str], question: str) -> tuple[str, str]:
    """Context = question-relevant chunks only (task-order requirement)."""
    body = "\n\n---\n\n".join(chunks) if chunks else "(该文献暂无 Markdown 正文)"
    user = (f"问题:{question}\n\n以下是该文献中与问题最相关的片段(已按原文"
            "顺序排列)。请只依据这些片段回答,并注明依据片段中的小节标题或"
            "位置线索;若片段不足以回答,请明说。\n\n" + body)
    return _SYSTEM_BASE, user


def build_kb_ask_prompt(snippets: list[dict], question: str) -> tuple[str, str]:
    parts = []
    for s in snippets:
        parts.append(f"【文献:{s['title']}】(库内标识:{s['folder']})\n{s['snippet']}")
    user = ("以下是知识库检索到的多篇文献片段。回答用户问题时注明每条结论来自"
            f"哪篇【文献】;若片段不足以回答,请明说。\n\n问题:{question}\n\n"
            + "\n\n".join(parts))
    return _SYSTEM_BASE, user


def parse_tags(raw: str) -> list[str]:
    """Model must answer with a JSON array; tolerate code fences."""
    t = raw.strip()
    if t.startswith("```"):
        t = t.strip("`")
        t = t[t.find("["):] if "[" in t else t
    start, end = t.find("["), t.rfind("]")
    if start == -1 or end == -1:
        raise RemoteError(f"tags answer is not a JSON array: {raw[:120]}")
    try:
        tags = json.loads(t[start:end + 1])
    except json.JSONDecodeError as e:
        raise RemoteError(f"tags JSON invalid: {e}") from e
    return [str(x).strip() for x in tags if str(x).strip()][:8]


# ---------------------------- recorded runner --------------------------------

def run_and_record(db: Database, provider: AiProvider, paper_id: int | None,
                   kind: str, system: str, user: str,
                   max_tokens: int = 1024) -> dict:
    """One provider call with full bookkeeping (ai_runs + api_usage)."""
    try:
        content = provider.chat(system, user, max_tokens=max_tokens)
    except NotConfigured as e:
        db.record_ai_run(paper_id, kind, provider.model, PROMPT_VERSION,
                         "not_configured", str(e), len(user), 0)
        db.record_api_call("ai", paper_id, kind)
        raise
    except RemoteError as e:
        db.record_ai_run(paper_id, kind, provider.model, PROMPT_VERSION,
                         "error", str(e), len(user), 0)
        db.record_api_call("ai", paper_id, kind)
        raise
    db.record_ai_run(paper_id, kind, provider.model, PROMPT_VERSION,
                     "done", "", len(user), len(content))
    db.record_api_call("ai", paper_id, kind)
    return {"status": "done", "content": content, "model": provider.model,
            "prompt_version": PROMPT_VERSION}
