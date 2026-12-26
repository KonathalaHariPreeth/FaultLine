from __future__ import annotations

import re
import sys
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import ollama
from pydantic import BaseModel

from config import OLLAMA_MODEL_NAME, OLLAMA_TEMPERATURE
from src.graph.knowledge_graph import CodeKnowledgeGraph
from src.parser.ast_parser import parse_repository
from src.retrieval.hybrid_retriever import HybridCodeRetriever, RetrievalResult
from src.retrieval.reranker import CodeReranker
from src.retrieval.vector_store import CodeVectorStore, make_collection_name

MAX_CONTEXT_CODE_CHARS = 1200
DEFAULT_NUM_CTX = 3072

SYSTEM_PROMPT = """You are a Senior Python Software Architect and Debugging Engineer.
Answer the user's question or diagnose the reported bug using ONLY the retrieved code contexts below.

Rules:
1. Cite exact file paths, function/class names, and line ranges (e.g., `src/parser/ast_parser.py` L51-L59).
2. Trace the call flow across functions when relevant—note how graph-linked callers/callees interact.
3. For bug localization, clearly structure your response with:
   - **Root Cause**: Exact file, symbol, and line range where the bug originates.
   - **Why It Happens**: Concise step-by-step execution trace.
   - **Suggested Fix**: Minimal, correct Python code patch.
4. If the retrieved contexts do not contain enough information to answer definitively, explicitly state what is missing instead of inventing files or symbols."""


class GenerationResponse(BaseModel):
    """Structured output returned by the local Ollama LLM."""

    answer: str
    thinking: str = ""
    model: str
    latency_sec: float
    prompt_chars: int
    context_node_ids: list[str]


def list_local_models() -> list[str]:
    """Return all locally installed Ollama model names (compatible across ollama-python versions)."""
    try:
        resp = ollama.list()
    except Exception:
        return []

    raw_models = getattr(resp, "models", None)
    if raw_models is None and isinstance(resp, dict):
        raw_models = resp.get("models", [])

    names: list[str] = []
    for m in raw_models or []:
        name = getattr(m, "model", None) or (m.get("model") or m.get("name") if isinstance(m, dict) else None)
        if name:
            names.append(str(name))
    return sorted(set(names))


def format_contexts_for_prompt(contexts: Any) -> str:
    """Format retrieved code nodes into a clean, numbered context block for the LLM."""
    if hasattr(contexts, "contexts"):
        contexts = contexts.contexts
    if not contexts:
        return "No code snippets were retrieved."

    blocks: list[str] = []
    for idx, ctx in enumerate(contexts, start=1):
        if not isinstance(ctx, dict):
            continue
        node_id = ctx.get("node_id", "unknown")
        file_path = ctx.get("file_path", "unknown")
        start_line = ctx.get("start_line", 1)
        end_line = ctx.get("end_line", 1)
        node_type = ctx.get("node_type", "code")
        hop = ctx.get("hop", 0)
        via = ctx.get("via_relation", "SEED")
        signature = ctx.get("signature", "")
        docstring = (ctx.get("docstring") or "").strip()
        code = (ctx.get("source_code") or "").strip()

        # Fallback to indexed document text if raw source_code isn't populated
        if not code:
            code = (ctx.get("document") or "").strip()

        if len(code) > MAX_CONTEXT_CODE_CHARS:
            code = code[:MAX_CONTEXT_CODE_CHARS] + "\n# ... [truncated for context budget]"

        header = (
            f"### Context {idx}: `{node_id}`\n"
            f"- Type: `{node_type}` | File: `{file_path}` (L{start_line}-L{end_line})\n"
            f"- Retrieval Origin: hop={hop} ({via})"
        )
        if signature:
            header += f"\n- Signature: `{signature}`"
        if docstring:
            header += f"\n- Docstring: {docstring}"

        blocks.append(f"{header}\n```python\n{code}\n```")

    return "\n\n".join(blocks)


def _split_think_tags(text: str) -> tuple[str, str]:
    """Separate inline <think>...</think> tags if a model emits them inside message content."""
    match = re.search(r"<think>(.*?)</think>", text, flags=re.DOTALL)
    if not match:
        return text.strip(), ""
    thinking = match.group(1).strip()
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    return cleaned, thinking


class LocalCodeLLM:
    """Local Ollama chat wrapper optimized for 4GB–6GB VRAM coding/reasoning models."""

    def __init__(
        self,
        model_name: str = OLLAMA_MODEL_NAME,
        temperature: float = OLLAMA_TEMPERATURE,
        num_ctx: int = DEFAULT_NUM_CTX,
    ) -> None:
        self.model_name = model_name
        self.temperature = temperature
        self.num_ctx = num_ctx

    def build_messages(
        self,
        query: str,
        contexts: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        """Construct system + user messages combining the query and Top-N code contexts."""
        context_block = format_contexts_for_prompt(contexts)
        user_prompt = (
            f"Retrieved Codebase Contexts:\n\n{context_block}\n\n"
            f"---\n"
            f"User Question / Bug Report:\n{query}\n\n"
            f"Provide a clear, grounded answer citing exact file paths and line numbers."
        )
        return [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

    def _chat_kwargs(
        self,
        messages: list[dict[str, str]],
        stream: bool,
        think: bool,
    ) -> dict[str, Any]:
        return {
            "model": self.model_name,
            "messages": messages,
            "stream": stream,
            "think": think,
            "keep_alive": "15m",
            "keep_alive": "15m",
            "options": {
                "temperature": self.temperature,
                "num_ctx": self.num_ctx,
                "num_predict": 1200 if think else 700,
            },
        }

    def generate(
        self,
        query: str,
        retrieval: RetrievalResult | list[dict[str, Any]],
        think: bool = False,
    ) -> GenerationResponse:
        """Run a blocking generation call and return structured answer + latency."""
        contexts = retrieval.contexts if hasattr(retrieval, "contexts") else retrieval
        messages = self.build_messages(query, contexts)
        prompt_chars = sum(len(m["content"]) for m in messages)

        t0 = time.perf_counter()
        try:
            kwargs = self._chat_kwargs(messages, stream=False, think=think)
            try:
                response = ollama.chat(**kwargs)
            except TypeError:
                # Fallback for older ollama-python versions that don't expose `think`
                kwargs.pop("think", None)
                response = ollama.chat(**kwargs)
        except Exception as exc:
            raise RuntimeError(
                f"Ollama call failed for model '{self.model_name}'. "
                f"Ensure Ollama is running and the model is pulled (`ollama list`). "
                f"Details: {exc}"
            ) from exc

        elapsed = round(time.perf_counter() - t0, 2)

        msg = getattr(response, "message", None)
        if msg is None and isinstance(response, dict):
            msg = response.get("message", {})

        raw_content = getattr(msg, "content", None)
        if raw_content is None and isinstance(msg, dict):
            raw_content = msg.get("content", "")
        raw_content = str(raw_content or "")

        api_thinking = getattr(msg, "thinking", None)
        if api_thinking is None and isinstance(msg, dict):
            api_thinking = msg.get("thinking", "")
        api_thinking = str(api_thinking or "").strip()

        answer, inline_thinking = _split_think_tags(raw_content)
        thinking = api_thinking or inline_thinking

        return GenerationResponse(
            answer=answer,
            thinking=thinking,
            model=self.model_name,
            latency_sec=elapsed,
            prompt_chars=prompt_chars,
            context_node_ids=[c.get("node_id", "") for c in contexts],
        )

    def generate_stream(
        self,
        query: str,
        retrieval: RetrievalResult | list[dict[str, Any]],
        think: bool = False,
    ) -> Generator[str, None, None]:
        """Yield answer tokens incrementally for live rendering in Streamlit."""
        contexts = retrieval.contexts if hasattr(retrieval, "contexts") else retrieval
        messages = self.build_messages(query, contexts)
        kwargs = self._chat_kwargs(messages, stream=True, think=think)

        try:
            stream = ollama.chat(**kwargs)
        except TypeError:
            kwargs.pop("think", None)
            stream = ollama.chat(**kwargs)

            if hasattr(stream, "message"):
                stream = [stream]

            yielded_any = False
            thinking_chunks: list[str] = []

            for chunk in stream:
                msg = chunk.get("message") if isinstance(chunk, dict) else getattr(chunk, "message", None)
                if not msg:
                    continue

                content = msg.get("content", "") if isinstance(msg, dict) else (getattr(msg, "content", "") or "")
                thinking = msg.get("thinking", "") if isinstance(msg, dict) else (getattr(msg, "thinking", "") or "")

                if thinking:
                    thinking_chunks.append(thinking)
                if content:
                    yielded_any = True
                    yield content

            if not yielded_any:
                if thinking_chunks:
                    yield "".join(thinking_chunks)
                else:
                    yield "Model returned an empty response. Try turning Thinking Mode off or switching to gemma4:e2b."


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    available = list_local_models()
    print(f"Detected local Ollama models: {available}")

    # Pick configured model if present, otherwise first available local model
    chosen_model = (
        OLLAMA_MODEL_NAME
        if OLLAMA_MODEL_NAME in available or not available
        else available[0]
    )

    print(f"\n[1/3] Indexing '{target}' (AST -> NetworkX -> ChromaDB)...")
    parsed = parse_repository(target)
    kg = CodeKnowledgeGraph()
    kg.build_from_parsed_repo(parsed)

    store = CodeVectorStore(collection_name=make_collection_name(parsed.repo_path))
    store.index_parsed_repo(parsed, reset=False)
    reranker = CodeReranker()
    retriever = HybridCodeRetriever(store, kg, reranker)

    query = (
        "How does this codebase prevent 'hub explosion' when traversing "
        "neighbors in the knowledge graph, and which method implements it?"
    )
    print(f"\n[2/3] Running Hybrid GraphRAG retrieval for:\n  {query}")
    retrieval_res = retriever.retrieve(query, mode="graphrag", top_n=5)
    for rank, c in enumerate(retrieval_res.contexts, start=1):
        print(f"  #{rank} [rerank={c['rerank_score']:.4f} | hop={c['hop']}] {c['node_id']}")

    print(f"\n[3/3] Generating answer locally with '{chosen_model}' (think=False)...")
    llm = LocalCodeLLM(model_name=chosen_model)
    result = llm.generate(query, retrieval_res, think=False)

    print(f"\n--- LLM Answer ({result.model} | {result.latency_sec}s) ---")
    print(result.answer)
