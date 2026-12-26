from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from config import (
    GRAPH_HOPS,
    MAX_GRAPH_CANDIDATES,
    RERANK_TOP_N,
    VECTOR_TOP_K,
)
from src.graph.knowledge_graph import CodeKnowledgeGraph
from src.parser.ast_parser import parse_repository
from src.retrieval.reranker import CodeReranker
from src.retrieval.vector_store import (
    CodeVectorStore,
    make_collection_name,
)

RetrievalMode = Literal["vector", "graphrag"]
RERANK_MAX_CODE_CHARS = 1200  # Trims noise and cuts CPU Cross-Encoder latency ~3x
MAX_RERANK_CANDIDATES = 14    # Prioritized executable candidates sent to Cross-Encoder


class RetrievalResult(BaseModel):
    """Structured output of a retrieval pass, including graph-expansion telemetry."""

    query: str
    mode: RetrievalMode
    seed_ids: list[str] = Field(default_factory=list)
    expanded_ids: list[str] = Field(default_factory=list)
    contexts: list[dict[str, Any]] = Field(default_factory=list)
    stats: dict[str, Any] = Field(default_factory=dict)


def _format_graph_aware_document(node: dict[str, Any]) -> str:
    """
    Build a concise, graph-aware text card for Cross-Encoder scoring.
    Includes call-chain provenance for hop >= 1 nodes so the Cross-Encoder
    understands why a helper function is linked to the user's query.
    """
    parts: list[str] = []

    hop = node.get("hop", 0)
    via_rel = node.get("via_relation", "SEED")
    via_src = node.get("via_source")
    via_doc = (node.get("via_source_docstring") or "").strip()

    if hop > 0 and via_src:
        if via_rel == "CALLS":
            link_desc = f"Directly called by `{via_src}`"
        elif via_rel == "CALLED_BY":
            link_desc = f"Calls `{via_src}`"
        else:
            link_desc = f"Linked via {via_rel} from `{via_src}`"
        if via_doc:
            link_desc += f" ({via_doc})"
        parts.append(f"Graph Context: {link_desc}")

    parts.extend(
        [
            f"Type: {node.get('node_type', 'unknown')}",
            f"ID: {node.get('node_id', '')}",
            f"File: {node.get('file_path', '')} "
            f"(lines {node.get('start_line', 1)}-{node.get('end_line', 1)})",
        ]
    )

    signature = node.get("signature", "")
    docstring = (node.get("docstring") or "").strip()
    calls = node.get("calls", []) or []
    source_code = (node.get("source_code", "") or "").strip()

    if signature:
        parts.append(f"Signature: {signature}")
    if docstring:
        parts.append(f"Docstring: {docstring}")
    if calls:
        parts.append(f"Calls: {', '.join(calls[:10])}")
    if source_code:
        parts.append(f"Code:\n{source_code[:RERANK_MAX_CODE_CHARS]}")
    return "\n".join(parts)


class HybridCodeRetriever:
    """
    Combines ChromaDB vector search, NetworkX 1–2 hop graph traversal,
    container deduplication, and graph-aware Cross-Encoder re-ranking.
    """

    def __init__(
        self,
        vector_store: CodeVectorStore,
        knowledge_graph: CodeKnowledgeGraph,
        reranker: CodeReranker | None = None,
    ) -> None:
        self.vector_store = vector_store
        self.knowledge_graph = knowledge_graph
        self.reranker = reranker

    def _enrich_from_graph(self, node_id: str, base_hit: dict[str, Any]) -> dict[str, Any]:
        """Attach full source_code and docstring from NetworkX onto a ChromaDB hit."""
        enriched = dict(base_hit)
        if self.knowledge_graph.graph.has_node(node_id):
            attrs = self.knowledge_graph.graph.nodes[node_id]
            enriched.setdefault("source_code", attrs.get("source_code", ""))
            enriched.setdefault("docstring", attrs.get("docstring", ""))
            enriched.setdefault("calls", attrs.get("calls", []))
            enriched.setdefault("imports", attrs.get("imports", []))
        return enriched

    def retrieve(
        self,
        query: str,
        mode: RetrievalMode = "graphrag",
        vector_top_k: int = VECTOR_TOP_K,
        hops: int = GRAPH_HOPS,
        max_candidates: int = MAX_GRAPH_CANDIDATES,
        top_n: int = RERANK_TOP_N,
    ) -> RetrievalResult:
        """
        Execute either:
          - mode='vector':   Standard Vector RAG baseline (top_n by cosine similarity)
          - mode='graphrag': Callable Seeds -> NetworkX Hops -> Graph-Aware Cross-Encoder Top-N
        """
        # --- Mode 1: Standard Vector RAG Baseline (untouched for fair benchmarking) ---
        if mode == "vector":
            raw_hits = self.vector_store.search(query, top_k=top_n)
            contexts: list[dict[str, Any]] = []
            for hit in raw_hits:
                item = self._enrich_from_graph(hit["node_id"], hit)
                item["hop"] = 0
                item["via_relation"] = "VECTOR_ONLY"
                item["via_source"] = None
                item["rerank_score"] = None
                contexts.append(item)

            ids = [c["node_id"] for c in contexts]
            return RetrievalResult(
                query=query,
                mode="vector",
                seed_ids=ids,
                expanded_ids=ids,
                contexts=contexts,
                stats={
                    "vector_seeds": len(ids),
                    "graph_candidates": len(ids),
                    "final_contexts": len(contexts),
                    "graph_discovered_in_top_n": 0,
                },
            )

        # --- Mode 2: Full Hybrid GraphRAG ---
        # Stage 1: Prefer executable code units (functions/methods) as semantic seeds
        vector_hits = self.vector_store.search(
            query,
            top_k=vector_top_k,
            node_types=["function", "method"],
        )
        # Fallback to all node types if the repository has no functions/methods
        if not vector_hits:
            vector_hits = self.vector_store.search(query, top_k=vector_top_k)
        if not vector_hits:
            return RetrievalResult(query=query, mode="graphrag")

        vector_by_id = {h["node_id"]: h for h in vector_hits}
        seed_ids = [h["node_id"] for h in vector_hits]

        # Stage 2: NetworkX 1–2 Hop Structural Expansion
        graph_nodes = self.knowledge_graph.get_neighbors(
            seed_node_ids=seed_ids,
            hops=hops,
            max_nodes=max_candidates,
        )

        # Deduplicate redundant file/class containers when callable symbols exist
        callable_nodes = [
            g for g in graph_nodes if g.get("node_type") in ("function", "method")
        ]
        selected_nodes = callable_nodes if len(callable_nodes) >= top_n else graph_nodes

        # Prioritize direct CALLS callees and closest hops before capping for CPU speed
        rel_priority = {"SEED": 0, "CALLS": 1, "CALLED_BY": 2, "DEFINES": 3, "DEFINED_IN": 4, "IMPORTS": 5}
        selected_nodes.sort(
            key=lambda g: (
                g.get("hop", 99),
                rel_priority.get(g.get("via_relation", ""), 9),
                -(vector_by_id[g["node_id"]]["vector_score"] if g["node_id"] in vector_by_id else -1.0),
            )
        )
        selected_nodes = selected_nodes[:MAX_RERANK_CANDIDATES]

        candidates: list[dict[str, Any]] = []
        for gnode in selected_nodes:
            nid = gnode["node_id"]
            if (
                gnode.get("node_type") == "file"
                and not (gnode.get("source_code") or "").strip()
                and not (gnode.get("docstring") or "").strip()
            ):
                continue

            vec_hit = vector_by_id.get(nid)
            candidates.append(
                {
                    "node_id": nid,
                    "name": gnode.get("name", ""),
                    "node_type": gnode.get("node_type", ""),
                    "file_path": gnode.get("file_path", ""),
                    "start_line": gnode.get("start_line", 1),
                    "end_line": gnode.get("end_line", 1),
                    "signature": gnode.get("signature", ""),
                    "docstring": gnode.get("docstring", ""),
                    "source_code": gnode.get("source_code", ""),
                    "calls": gnode.get("calls", []),
                    "hop": gnode.get("hop", 0),
                    "via_relation": gnode.get("via_relation", "SEED"),
                    "via_source": gnode.get("via_source"),
                    "via_source_docstring": gnode.get("via_source_docstring", ""),
                    "vector_score": vec_hit["vector_score"] if vec_hit else None,
                    "document": _format_graph_aware_document(gnode),
                }
            )

        expanded_ids = [c["node_id"] for c in candidates]

        # Stage 3: Graph-Aware Cross-Encoder Re-Ranking
        if self.reranker is not None:
            final_contexts = self.reranker.rerank(
                query=query,
                candidates=candidates,
                top_n=top_n,
            )
        else:
            candidates.sort(
                key=lambda x: (x["vector_score"] is not None, x["vector_score"] or -1.0),
                reverse=True,
            )
            final_contexts = candidates[:top_n]

        graph_discovered = sum(1 for c in final_contexts if c.get("hop", 0) > 0)

        return RetrievalResult(
            query=query,
            mode="graphrag",
            seed_ids=seed_ids,
            expanded_ids=expanded_ids,
            contexts=final_contexts,
            stats={
                "vector_seeds": len(seed_ids),
                "graph_candidates": len(candidates),
                "final_contexts": len(final_contexts),
                "graph_discovered_in_top_n": graph_discovered,
            },
        )


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    parsed = parse_repository(target)

    kg = CodeKnowledgeGraph()
    kg.build_from_parsed_repo(parsed)

    col_name = make_collection_name(parsed.repo_path)
    store = CodeVectorStore(collection_name=col_name)
    store.index_parsed_repo(parsed, reset=False)

    reranker = CodeReranker()
    retriever = HybridCodeRetriever(
        vector_store=store,
        knowledge_graph=kg,
        reranker=reranker,
    )

    test_query = (
        "How does the pipeline go from parsing Python files to building "
        "import and call edges in the knowledge graph?"
    )
    graph_res = retriever.retrieve(test_query, mode="graphrag", top_n=5)
    print(f"\nHybrid GraphRAG Top 5 ({graph_res.stats}):")
    for rank, ctx in enumerate(graph_res.contexts, start=1):
        print(
            f"  #{rank} [rerank={ctx['rerank_score']:.4f} | hop={ctx['hop']} "
            f"({ctx['via_relation']:9s})] {ctx['node_id']}"
        )