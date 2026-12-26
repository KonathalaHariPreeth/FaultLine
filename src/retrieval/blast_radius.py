from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

import networkx as nx

from src.llm.repo_scanner import extract_nx_graph


@dataclass
class ImpactedNode:
    node_id: str
    name: str
    node_type: str
    file_path: str
    start_line: int
    end_line: int
    hop: int
    relation: str
    chain: list[str] = field(default_factory=list)


@dataclass
class BlastRadiusReport:
    query: str
    seed_nodes: list[str]
    seed_files: list[str]
    max_depth: int
    impacted_nodes: list[ImpactedNode] = field(default_factory=list)
    impacted_files: list[str] = field(default_factory=list)
    risk_level: str = "Low"
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "query": self.query,
            "seed_nodes": self.seed_nodes,
            "seed_files": self.seed_files,
            "max_depth": self.max_depth,
            "risk_level": self.risk_level,
            "impacted_file_count": len(self.impacted_files),
            "impacted_symbol_count": len(self.impacted_nodes),
            "impacted_files": self.impacted_files,
            "impacted_nodes": [
                {
                    "node_id": n.node_id,
                    "name": n.name,
                    "node_type": n.node_type,
                    "file_path": n.file_path,
                    "start_line": n.start_line,
                    "end_line": n.end_line,
                    "hop": n.hop,
                    "relation": n.relation,
                    "chain": n.chain,
                }
                for n in self.impacted_nodes
            ],
            "error": self.error,
        }


def _norm_path(path_str: str) -> str:
    return path_str.replace("\\", "/").lstrip("./").strip()


def resolve_target_seeds(graph: nx.DiGraph, target: str) -> list[str]:
    """Resolve a node_id, relative file path, or symbol name to graph seed node IDs."""
    raw = (target or "").strip()
    if not raw:
        return []

    # 1. Exact node ID match
    if raw in graph:
        attrs = graph.nodes[raw]
        if attrs.get("node_type") == "file":
            file_norm = _norm_path(attrs.get("file_path") or raw)
            seeds = [raw]
            for nid, ndata in graph.nodes(data=True):
                if _norm_path(str(ndata.get("file_path", ""))) == file_norm and nid != raw:
                    seeds.append(str(nid))
            return seeds
        return [raw]

    norm_q = _norm_path(raw)
    low_q = norm_q.lower()

    # 2. Match by file path (includes all symbols defined inside that file)
    file_matches: list[str] = []
    for nid, attrs in graph.nodes(data=True):
        fpath = _norm_path(str(attrs.get("file_path", "")))
        if fpath and (fpath.lower() == low_q or fpath.lower().endswith("/" + low_q)):
            file_matches.append(str(nid))
    if file_matches:
        return sorted(file_matches)

    # 3. Exact symbol name match (e.g., "calculate_tax" or "OrderService.create")
    exact_sym = [
        str(nid)
        for nid, attrs in graph.nodes(data=True)
        if str(attrs.get("name", "")).lower() == low_q
        or str(nid).lower().endswith("::" + low_q)
    ]
    if exact_sym:
        return sorted(exact_sym)

    # 4. Partial substring fallback
    partial = [
        str(nid)
        for nid, attrs in graph.nodes(data=True)
        if low_q in str(nid).lower() or low_q in str(attrs.get("name", "")).lower()
    ]
    return sorted(partial)[:10]


def _classify_risk(impacted_files: int, impacted_symbols: int) -> str:
    if impacted_files >= 5 or impacted_symbols >= 12:
        return "Critical"
    if impacted_files >= 3 or impacted_symbols >= 6:
        return "High"
    if impacted_files >= 1 or impacted_symbols >= 2:
        return "Medium"
    return "Low"


def compute_blast_radius(
    repo_state: Any,
    target: str,
    max_depth: int = 4,
    include_imports: bool = True,
) -> BlastRadiusReport:
    """Run reverse BFS over incoming CALLS/IMPORTS edges to trace upstream impact."""
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return BlastRadiusReport(
            query=target,
            seed_nodes=[],
            seed_files=[],
            max_depth=max_depth,
            error="Could not locate the Knowledge Graph.",
        )

    seeds = resolve_target_seeds(graph, target)
    if not seeds:
        return BlastRadiusReport(
            query=target,
            seed_nodes=[],
            seed_files=[],
            max_depth=max_depth,
            error=f"No symbol or file matched '{target}'.",
        )

    allowed_relations = {"CALLS", "IMPORTS"} if include_imports else {"CALLS"}
    seed_set = set(seeds)
    seed_files = sorted(
        {
            _norm_path(str(graph.nodes[s].get("file_path") or s.split("::")[0]))
            for s in seeds
            if s in graph
        }
    )
    seed_file_set = set(seed_files)

    visited: set[str] = set(seeds)
    queue: deque[tuple[str, int, list[str]]] = deque((s, 0, [s]) for s in seeds)
    impacted: list[ImpactedNode] = []

    while queue:
        curr, depth, chain = queue.popleft()
        if depth >= max_depth:
            continue

        for src, _, edata in graph.in_edges(curr, data=True):
            rel = str(edata.get("relation", "")).upper()
            if rel not in allowed_relations:
                continue
            src_id = str(src)
            if src_id in visited:
                continue

            visited.add(src_id)
            next_chain = chain + [src_id]
            attrs = graph.nodes[src_id]
            fpath = _norm_path(str(attrs.get("file_path") or src_id.split("::")[0]))

            impacted.append(
                ImpactedNode(
                    node_id=src_id,
                    name=str(attrs.get("name") or src_id),
                    node_type=str(attrs.get("node_type") or "symbol"),
                    file_path=fpath,
                    start_line=int(attrs.get("start_line") or 1),
                    end_line=int(attrs.get("end_line") or 1),
                    hop=depth + 1,
                    relation=rel,
                    chain=next_chain,
                )
            )
            queue.append((src_id, depth + 1, next_chain))

    impacted.sort(key=lambda n: (n.hop, n.file_path, n.start_line, n.name))

    external_files = sorted(
        {n.file_path for n in impacted if n.file_path and n.file_path not in seed_file_set}
    )
    risk = _classify_risk(len(external_files), len(impacted))

    return BlastRadiusReport(
        query=target,
        seed_nodes=seeds,
        seed_files=seed_files,
        max_depth=max_depth,
        impacted_nodes=impacted,
        impacted_files=external_files,
        risk_level=risk,
    )