from __future__ import annotations

import hashlib
import re
import sys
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
MAX_SOURCE_CHARS = 1800  # Keeps chunks cleanly within BGE's 512-token limit


def make_collection_name(repo_path: str | Path) -> str:
    """Create a deterministic, ChromaDB-safe collection name for a repository path."""
    resolved = str(Path(repo_path).resolve())
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", Path(resolved).name).strip("_").lower() or "repo"
    short_hash = hashlib.md5(resolved.encode("utf-8")).hexdigest()[:8]
    # ChromaDB collection names must be 3–63 chars and start/end with alphanumeric
    name = f"code_{slug[:40]}_{short_hash}"
    return name


def format_node_document(node: CodeNode) -> str:
    """Build a structured text representation of a CodeNode for semantic embedding."""
    parts = [
        f"Type: {node.node_type}",
        f"ID: {node.node_id}",
        f"File: {node.file_path} (lines {node.start_line}-{node.end_line})",
    ]
    if node.signature:
        parts.append(f"Signature: {node.signature}")
    if node.docstring:
        parts.append(f"Docstring: {node.docstring}")
    if node.calls:
        parts.append(f"Calls: {', '.join(node.calls[:15])}")
    if node.source_code.strip():
        snippet = node.source_code[:MAX_SOURCE_CHARS]
        parts.append(f"Code:\n{snippet}")
    return "\n".join(parts)


class CodeVectorStore:
    """Local persistent ChromaDB store powered by BAAI/bge-small-en-v1.5 on CPU."""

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

        self.client = chromadb.PersistentClient(path=str(self.persist_dir))
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

        # Allow sharing a loaded embedder across instances (useful later in Streamlit)
        self.embedder = embedder or SentenceTransformer(model_name, device=device)

    def reset_collection(self) -> None:
        """Delete and recreate the collection so re-indexing never leaves stale nodes."""
        try:
            self.client.delete_collection(name=self.collection_name)
        except Exception:
            pass
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            metadata={"hnsw:space": "cosine"},
        )

    def index_parsed_repo(
        self,
        parsed_repo: ParsedRepository,
        reset: bool = True,
        batch_size: int = 32,
    ) -> int:
        """Embed and store all non-empty code nodes from a parsed repository."""
        if reset:
            self.reset_collection()

        # Skip completely empty files (e.g., 0-byte __init__.py stubs)
        indexable_nodes = [
            n
            for n in parsed_repo.nodes
            if n.node_type != "file" or n.source_code.strip() or n.docstring.strip()
        ]
        if not indexable_nodes:
            return 0

        documents = [format_node_document(n) for n in indexable_nodes]
        embeddings = self.embedder.encode(
            documents,
            batch_size=batch_size,
            normalize_embeddings=True,
            show_progress_bar=False,
        ).tolist()

        ids = [n.node_id for n in indexable_nodes]
        # ChromaDB metadata only supports str, int, float, bool (no None or lists)
        metadatas = [
            {
                "name": n.name,
                "node_type": n.node_type,
                "file_path": n.file_path,
                "start_line": int(n.start_line),
                "end_line": int(n.end_line),
                "signature": n.signature[:300],
                "parent_id": n.parent_id or "",
            }
            for n in indexable_nodes
        ]

        # Upsert in batches for safe memory usage on larger repositories
        for start in range(0, len(ids), batch_size):
            end = start + batch_size
            self.collection.upsert(
                ids=ids[start:end],
                embeddings=embeddings[start:end],
                documents=documents[start:end],
                metadatas=metadatas[start:end],
            )

        return len(ids)

    def search(
        self,
        query: str,
        top_k: int = VECTOR_TOP_K,
        node_types: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Retrieve the top-K semantically similar code nodes for a query."""
        total = self.collection.count()
        if total == 0:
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

        hits: list[dict[str, Any]] = []
        ids = results["ids"][0]
        docs = results["documents"][0]
        metas = results["metadatas"][0]
        distances = results["distances"][0]

        for node_id, doc, meta, dist in zip(ids, docs, metas, distances):
            # In cosine space, distance = 1 - cosine_similarity
            similarity = round(max(0.0, 1.0 - float(dist)), 4)
            hits.append(
                {
                    "node_id": node_id,
                    "vector_score": similarity,
                    "document": doc,
                    **meta,
                }
            )
        return hits

    def count(self) -> int:
        return self.collection.count()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    parsed = parse_repository(target)

    col_name = make_collection_name(parsed.repo_path)
    print(f"Loading embedding model ({EMBEDDING_MODEL_NAME}) on {EMBEDDING_DEVICE}...")
    store = CodeVectorStore(collection_name=col_name)

    indexed = store.index_parsed_repo(parsed, reset=True)
    print(f"Indexed {indexed} code nodes into ChromaDB collection '{col_name}'.")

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