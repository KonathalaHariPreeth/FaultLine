from __future__ import annotations

import hashlib
import re
import sys
import time
from pathlib import Path
from typing import Any

import chromadb
from sentence_transformers import SentenceTransformer

from config import (
    CHROMA_DIR,
    EMBEDDING_DEVICE,
    EMBEDDING_MODEL_NAME,
    VECTOR_TOP_K,
)
from src.parser.ast_parser import CodeNode, ParsedRepository, parse_repository

# BGE models use this prefix on queries (never on indexed documents) for optimal retrieval
BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "
MAX_SOURCE_CHARS = 1400  # Keeps full formatted doc cleanly within BGE's 512-token limit
CHROMA_UPSERT_CHUNK = 256
CHROMA_DELETE_CHUNK = 500


def _resolve_device(requested: str | None) -> str:
    """Resolve 'auto'/'cuda'/'cpu' safely without crashing on CPU-only PyTorch."""
    req = (requested or "auto").strip().lower()
    try:
        import torch

        has_cuda = bool(torch.cuda.is_available())
    except Exception:
        has_cuda = False

    if req == "auto":
        return "cuda" if has_cuda else "cpu"
    if req.startswith("cuda") and not has_cuda:
        return "cpu"
    return req


def _release_cuda_cache(device: str) -> None:
    """Free unused PyTorch VRAM cache after indexing so Ollama keeps maximum headroom."""
    if not device.startswith("cuda"):
        return
    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


def make_collection_name(repo_path: str | Path) -> str:
    """Create a deterministic, ChromaDB-safe collection name for a repository path."""
    resolved = str(Path(repo_path).resolve())
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", Path(resolved).name).strip("_").lower() or "repo"
    short_hash = hashlib.md5(resolved.encode("utf-8")).hexdigest()[:8]
    # ChromaDB collection names must be 3–63 chars and start/end with alphanumeric
    return f"code_{slug[:40]}_{short_hash}"


def format_node_document(node: CodeNode) -> str:
    """Build a structured text representation of a CodeNode for semantic embedding."""
    signature = getattr(node, "signature", "") or ""
    docstring = getattr(node, "docstring", "") or ""
    calls = getattr(node, "calls", None) or []
    source_code = getattr(node, "source_code", "") or ""

    parts = [
        f"Type: {node.node_type}",
        f"ID: {node.node_id}",
        f"File: {node.file_path} (lines {node.start_line}-{node.end_line})",
    ]
    if signature:
        parts.append(f"Signature: {signature}")
    if docstring:
        parts.append(f"Docstring: {docstring}")
    if calls:
        parts.append(f"Calls: {', '.join(calls[:15])}")
    if source_code.strip():
        parts.append(f"Code:\n{source_code[:MAX_SOURCE_CHARS]}")
    return "\n".join(parts)


def _hash_document(model_name: str, document: str) -> str:
    """Compute a short deterministic hash tied to both embedding model and content."""
    payload = f"{model_name}\n{document}".encode("utf-8", errors="ignore")
    return hashlib.sha256(payload).hexdigest()[:16]


class CodeVectorStore:
    """Local persistent ChromaDB store with SHA-256 incremental indexing."""

    def __init__(
        self,
        collection_name: str,
        persist_dir: Path = CHROMA_DIR,
        model_name: str = EMBEDDING_MODEL_NAME,
        device: str = EMBEDDING_DEVICE,
        embedder: SentenceTransformer | None = None,
    ) -> None:
        self.collection_name = collection_name
        self.persist_dir = Path(persist_dir)
        self.persist_dir.mkdir(parents=True, exist_ok=True)
        self.model_name = model_name
        self.device = _resolve_device(device)
        self.last_index_stats: dict[str, Any] = {}

        self.client = chromadb.PersistentClient(path=str(self.persist_dir))
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

        # Allow sharing a loaded embedder across instances (e.g., Streamlit cache)
        self.embedder = embedder or SentenceTransformer(model_name, device=self.device)
        if embedder is not None and hasattr(embedder, "device"):
            self.device = str(embedder.device)

    def reset_collection(self) -> None:
        """Delete and recreate the collection for a clean full rebuild."""
        try:
            self.client.delete_collection(name=self.collection_name)
        except Exception:
            pass
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def _load_existing_hashes(self) -> dict[str, str]:
        """Fetch stored node_id -> content_hash pairs without loading vector payloads."""
        if self.collection.count() == 0:
            return {}
        existing = self.collection.get(include=["metadatas"])
        ids = existing.get("ids") or []
        metas = existing.get("metadatas") or []
        return {
            node_id: str((meta or {}).get("content_hash", ""))
            for node_id, meta in zip(ids, metas)
        }

    def index_parsed_repo(
        self,
        parsed_repo: ParsedRepository,
        reset: bool = False,
        batch_size: int | None = None,
    ) -> int:
        """Incrementally embed and sync all non-empty code nodes from a parsed repository.

        Only newly added or modified nodes are embedded; deleted nodes are pruned
        automatically. Pass ``reset=True`` to force a full rebuild from scratch.
        """
        t0 = time.perf_counter()

        if reset:
            self.reset_collection()
            existing_hashes: dict[str, str] = {}
        else:
            existing_hashes = self._load_existing_hashes()

        # Skip completely empty file stubs and deduplicate node IDs
        unique_nodes: dict[str, CodeNode] = {}
        for n in parsed_repo.nodes:
            source_code = getattr(n, "source_code", "") or ""
            docstring = getattr(n, "docstring", "") or ""
            if n.node_type == "file" and not source_code.strip() and not docstring.strip():
                continue
            unique_nodes[n.node_id] = n

        # 1. Prune nodes that were deleted or renamed since the last index
        stale_ids = [nid for nid in existing_hashes if nid not in unique_nodes]
        for start in range(0, len(stale_ids), CHROMA_DELETE_CHUNK):
            self.collection.delete(ids=stale_ids[start : start + CHROMA_DELETE_CHUNK])

        if not unique_nodes:
            self.last_index_stats = {
                "total_nodes": 0,
                "added": 0,
                "updated": 0,
                "unchanged": 0,
                "removed": len(stale_ids),
                "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
                "device": self.device,
            }
            return 0

        # 2. Diff SHA-256 content hashes to isolate only new or modified nodes
        nodes_to_upsert: list[CodeNode] = []
        docs_to_upsert: list[str] = []
        hashes_to_upsert: list[str] = []
        added_count = 0
        updated_count = 0
        unchanged_count = 0

        for nid, node in unique_nodes.items():
            doc = format_node_document(node)
            doc_hash = _hash_document(self.model_name, doc)
            prev_hash = existing_hashes.get(nid)

            if prev_hash == doc_hash:
                unchanged_count += 1
                continue

            if prev_hash is None:
                added_count += 1
            else:
                updated_count += 1

            nodes_to_upsert.append(node)
            docs_to_upsert.append(doc)
            hashes_to_upsert.append(doc_hash)

        # 3. Embed and upsert only the changed subset
        if nodes_to_upsert:
            effective_batch = batch_size or (64 if self.device.startswith("cuda") else 32)
            embeddings = self.embedder.encode(
                docs_to_upsert,
                batch_size=effective_batch,
                normalize_embeddings=True,
                show_progress_bar=False,
            ).tolist()
            _release_cuda_cache(self.device)

            ids = [n.node_id for n in nodes_to_upsert]
            # ChromaDB metadata only supports str, int, float, bool (no None or lists)
            metadatas = [
                {
                    "name": n.name or "",
                    "node_type": n.node_type or "",
                    "file_path": n.file_path or "",
                    "start_line": int(n.start_line),
                    "end_line": int(n.end_line),
                    "signature": (getattr(n, "signature", "") or "")[:300],
                    "parent_id": getattr(n, "parent_id", None) or "",
                    "content_hash": doc_hash,
                }
                for n, doc_hash in zip(nodes_to_upsert, hashes_to_upsert)
            ]

            for start in range(0, len(ids), CHROMA_UPSERT_CHUNK):
                end = start + CHROMA_UPSERT_CHUNK
                self.collection.upsert(
                    ids=ids[start:end],
                    embeddings=embeddings[start:end],
                    documents=docs_to_upsert[start:end],
                    metadatas=metadatas[start:end],
                )

        self.last_index_stats = {
            "total_nodes": len(unique_nodes),
            "added": added_count,
            "updated": updated_count,
            "unchanged": unchanged_count,
            "removed": len(stale_ids),
            "elapsed_ms": round((time.perf_counter() - t0) * 1000, 1),
            "device": self.device,
        }
        return len(unique_nodes)

    def search(
        self,
        query: str,
        top_k: int = VECTOR_TOP_K,
        node_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve the top-K semantically similar code nodes for a query."""
        total = self.collection.count()
        if total == 0 or not query.strip():
            return []

        prefixed_query = f"{BGE_QUERY_PREFIX}{query}"
        query_vec = self.embedder.encode(
            [prefixed_query],
            normalize_embeddings=True,
            show_progress_bar=False,
        )[0].tolist()

        where_filter = {"node_type": {"$in": node_types}} if node_types else None
        results = self.collection.query(
            query_embeddings=[query_vec],
            n_results=min(top_k, total),
            where=where_filter,
            include=["documents", "metadatas", "distances"],
        )

        ids = (results.get("ids") or [[]])[0]
        if not ids:
            return []

        docs = results["documents"][0]
        metas = results["metadatas"][0]
        distances = results["distances"][0]

        hits: list[dict[str, Any]] = []
        for node_id, doc, meta, dist in zip(ids, docs, metas, distances):
            # In cosine space, distance = 1 - cosine_similarity
            similarity = round(max(0.0, 1.0 - float(dist)), 4)
            hits.append(
                {
                    "node_id": node_id,
                    "vector_score": similarity,
                    "document": doc,
                    **(meta or {}),
                }
            )
        return hits

    def count(self) -> int:
        return self.collection.count()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    parsed = parse_repository(target)

    col_name = make_collection_name(parsed.repo_path)
    resolved_dev = _resolve_device(EMBEDDING_DEVICE)
    print(f"Loading embedding model ({EMBEDDING_MODEL_NAME}) on {resolved_dev}...")
    store = CodeVectorStore(collection_name=col_name)

    indexed = store.index_parsed_repo(parsed, reset=False)
    stats = store.last_index_stats
    print(
        f"Synced {indexed} nodes into '{col_name}' in {stats['elapsed_ms']} ms "
        f"(+{stats['added']} added, ~{stats['updated']} updated, "
        f"={stats['unchanged']} cached, -{stats['removed']} removed)."
    )

    sample_queries = [
        "How does the system expand neighbor nodes in the knowledge graph?",
        "Where are Python function signatures and docstrings extracted from AST?",
    ]
    for q in sample_queries:
        print(f"\nQuery: {q}")
        for rank, hit in enumerate(store.search(q, top_k=4), start=1):
            print(
                f"  #{rank} [score={hit['vector_score']:.4f}] "
                f"({hit['node_type']:8s}) {hit['node_id']}"
            )