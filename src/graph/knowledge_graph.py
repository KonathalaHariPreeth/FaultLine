from __future__ import annotations

import json
import sys
from collections import Counter, deque
from pathlib import Path
from typing import Any

import networkx as nx

from config import GRAPH_HOPS, GRAPHS_DIR, MAX_GRAPH_CANDIDATES
from src.parser.ast_parser import CodeNode, ParsedRepository, parse_repository


def _file_path_to_module(rel_path: str) -> str:
    """Convert 'src/parser/ast_parser.py' -> 'src.parser.ast_parser'."""
    posix = rel_path.replace("\\", "/")
    if posix.endswith("/__init__.py"):
        posix = posix[: -len("/__init__.py")]
    elif posix.endswith(".py"):
        posix = posix[: -len(".py")]
    return posix.replace("/", ".")


def _resolve_relative_import(current_file: str, import_str: str) -> str:
    """Resolve leading-dot relative imports against the current file's package."""
    if not import_str.startswith("."):
        return import_str

    dots = len(import_str) - len(import_str.lstrip("."))
    remainder = import_str.lstrip(".")
    parts = _file_path_to_module(current_file).split(".")

    # Drop the filename (and parent packages for '..' etc.)
    package_parts = parts[:-dots] if dots <= len(parts) else []
    if remainder:
        package_parts.append(remainder)
    return ".".join(p for p in package_parts if p)


class CodeKnowledgeGraph:
    """Directed codebase graph supporting symbol resolution, BFS traversal, and JSON persistence."""

    def __init__(self, repo_path: str = "") -> None:
        self.repo_path: str = repo_path
        self.graph: nx.DiGraph = nx.DiGraph()

    def build_from_parsed_repo(self, parsed_repo: ParsedRepository) -> None:
        """Populate graph nodes and resolve DEFINES, IMPORTS, and CALLS edges."""
        self.repo_path = parsed_repo.repo_path
        self.graph.clear()

        # --- Lookup tables for resolving imports and function calls ---
        file_by_module: dict[str, str] = {}            # "config" -> "config.py"
        nodes_by_file: dict[str, list[CodeNode]] = {}  # "a.py" -> [CodeNode, ...]
        nodes_by_name: dict[str, list[CodeNode]] = {}  # "parse_file" -> [CodeNode, ...]
        methods_by_class: dict[str, dict[str, str]] = {}  # class_id -> {method_name: method_id}
        imported_files_by_file: dict[str, set[str]] = {}  # file_id -> {target_file_id, ...}

        # Pass 1: Add all nodes and index them
        for node in parsed_repo.nodes:
            self.graph.add_node(
                node.node_id,
                name=node.name,
                node_type=node.node_type,
                file_path=node.file_path,
                start_line=node.start_line,
                end_line=node.end_line,
                signature=node.signature,
                docstring=node.docstring,
                source_code=node.source_code,
                parent_id=node.parent_id,
                imports=node.imports,
                calls=node.calls,
                bases=node.bases,
            )

            nodes_by_file.setdefault(node.file_path, []).append(node)
            if node.node_type != "file":
                nodes_by_name.setdefault(node.name, []).append(node)

            if node.node_type == "file":
                mod_name = _file_path_to_module(node.file_path)
                file_by_module[mod_name] = node.node_id
            elif node.node_type == "method" and node.parent_id:
                methods_by_class.setdefault(node.parent_id, {})[node.name] = node.node_id

        # Pass 2: Add DEFINES and IMPORTS edges
        for node in parsed_repo.nodes:
            # 1) DEFINES: parent -> child
            if node.parent_id and self.graph.has_node(node.parent_id):
                self.graph.add_edge(node.parent_id, node.node_id, relation="DEFINES")

            # 2) IMPORTS: file -> imported local file
            if node.node_type == "file":
                imported_targets: set[str] = set()
                for raw_imp in node.imports:
                    resolved = _resolve_relative_import(node.file_path, raw_imp)
                    target_file = self._match_module_to_file(resolved, file_by_module)
                    if target_file and target_file != node.node_id:
                        self.graph.add_edge(node.node_id, target_file, relation="IMPORTS")
                        imported_targets.add(target_file)
                imported_files_by_file[node.node_id] = imported_targets

        # Pass 3: Resolve and add CALLS edges
        for node in parsed_repo.nodes:
            if not node.calls:
                continue

            imported_files = imported_files_by_file.get(node.file_path, set())
            enclosing_class_id = (
                node.parent_id
                if node.node_type == "method"
                else (node.node_id if node.node_type == "class" else None)
            )

            for raw_call in node.calls:
                target_id = self._resolve_call_target(
                    caller=node,
                    raw_call=raw_call,
                    enclosing_class_id=enclosing_class_id,
                    imported_files=imported_files,
                    nodes_by_file=nodes_by_file,
                    nodes_by_name=nodes_by_name,
                    methods_by_class=methods_by_class,
                )
                if target_id and target_id != node.node_id:
                    self.graph.add_edge(node.node_id, target_id, relation="CALLS")
        _ingest_explicit_parsed_edges(self.graph, parsed_repo)

    @staticmethod
    def _match_module_to_file(module_path: str, file_by_module: dict[str, str]) -> str | None:
        """Match 'src.parser.ast_parser.CodeNode' to 'src/parser/ast_parser.py'."""
        parts = module_path.split(".")
        while parts:
            candidate = ".".join(parts)
            if candidate in file_by_module:
                return file_by_module[candidate]
            parts.pop()
        return None

    def _resolve_call_target(
        self,
        caller: CodeNode,
        raw_call: str,
        enclosing_class_id: str | None,
        imported_files: set[str],
        nodes_by_file: dict[str, list[CodeNode]],
        nodes_by_name: dict[str, list[CodeNode]],
        methods_by_class: dict[str, dict[str, str]],
    ) -> str | None:
        """Resolve a raw AST call expression to an internal repo node_id (ignoring builtins/stdlib)."""
        # Case A: self.method() or cls.method() inside a class
        if (raw_call.startswith("self.") or raw_call.startswith("cls.")) and enclosing_class_id:
            method_name = raw_call.split(".", 1)[1]
            # Only handle direct method calls (ignore self.items.append)
            if "." not in method_name:
                class_methods = methods_by_class.get(enclosing_class_id, {})
                if method_name in class_methods:
                    return class_methods[method_name]
            return None

        # Extract the terminal symbol name (e.g., 'ast_parser.parse_file' -> 'parse_file')
        symbol_name = raw_call.rsplit(".", 1)[-1]
        candidates = nodes_by_name.get(symbol_name, [])
        if not candidates:
            return None

        # Priority 1: Symbol defined in the same file
        same_file = [c for c in candidates if c.file_path == caller.file_path]
        if len(same_file) == 1:
            return same_file[0].node_id

        # Priority 2: Symbol defined in a file explicitly imported by this file
        in_imported = [c for c in candidates if c.file_path in imported_files]
        if len(in_imported) == 1:
            return in_imported[0].node_id

        # Priority 3: Qualified call matching 'ClassName.method' or 'module.func'
        if "." in raw_call:
            qualifier = raw_call.rsplit(".", 1)[0].rsplit(".", 1)[-1]
            for c in candidates:
                if c.parent_id and c.parent_id.endswith(f"::{qualifier}"):
                    return c.node_id
                if Path(c.file_path).stem == qualifier:
                    return c.node_id

        # Priority 4: Globally unique symbol across the repository
        if len(candidates) == 1:
            return candidates[0].node_id

        return None

    def get_neighbors(
        self,
        seed_node_ids: list[str],
        hops: int = GRAPH_HOPS,
        max_nodes: int = MAX_GRAPH_CANDIDATES,
    ) -> list[dict[str, Any]]:
        """
        Expand seed nodes via selective BFS up to `hops` distance,
        tracking provenance (`via_source` and `via_source_docstring`) for each hop.
        """
        visited: dict[str, dict[str, Any]] = {}
        queue: deque[tuple[str, int]] = deque()

        for seed_id in seed_node_ids:
            if self.graph.has_node(seed_id) and seed_id not in visited:
                visited[seed_id] = {
                    "node_id": seed_id,
                    "hop": 0,
                    "via_relation": "SEED",
                    "via_source": None,
                    "via_source_docstring": "",
                    **self.graph.nodes[seed_id],
                }
                queue.append((seed_id, 0))

        while queue and len(visited) < max_nodes:
            current_id, depth = queue.popleft()
            if depth >= hops:
                continue

            current_attrs = self.graph.nodes[current_id]
            current_type = current_attrs.get("node_type")
            current_doc = (current_attrs.get("docstring") or "").strip()
            neighbor_candidates: list[tuple[str, str]] = []

            # 1) Outgoing CALLS (callees / helper functions) — highest priority
            for nbr in self.graph.successors(current_id):
                rel = self.graph.edges[current_id, nbr].get("relation")
                if rel == "CALLS":
                    neighbor_candidates.append((nbr, "CALLS"))

            # 2) Incoming CALLS (callers / upstream usage)
            for nbr in self.graph.predecessors(current_id):
                rel = self.graph.edges[nbr, current_id].get("relation")
                if rel == "CALLS":
                    neighbor_candidates.append((nbr, "CALLED_BY"))

            # 3) Upward DEFINES (enclosing class/file for context)
            for nbr in self.graph.predecessors(current_id):
                rel = self.graph.edges[nbr, current_id].get("relation")
                if rel == "DEFINES":
                    neighbor_candidates.append((nbr, "DEFINED_IN"))

            # 4) Downward DEFINES only for classes (avoids file hub explosion)
            if current_type == "class":
                for nbr in self.graph.successors(current_id):
                    rel = self.graph.edges[current_id, nbr].get("relation")
                    if rel == "DEFINES":
                        neighbor_candidates.append((nbr, "DEFINES"))

            # 5) Outgoing IMPORTS (file dependencies)
            for nbr in self.graph.successors(current_id):
                rel = self.graph.edges[current_id, nbr].get("relation")
                if rel == "IMPORTS":
                    neighbor_candidates.append((nbr, "IMPORTS"))

            for nbr_id, via_rel in neighbor_candidates:
                if len(visited) >= max_nodes:
                    break
                if nbr_id not in visited:
                    visited[nbr_id] = {
                        "node_id": nbr_id,
                        "hop": depth + 1,
                        "via_relation": via_rel,
                        "via_source": current_id,
                        "via_source_docstring": current_doc,
                        **self.graph.nodes[nbr_id],
                    }
                    queue.append((nbr_id, depth + 1))

        return list(visited.values())
    def get_subgraph(self, node_ids: list[str]) -> nx.DiGraph:
        """Return the induced directed subgraph for visualization (e.g., PyVis in Streamlit)."""
        valid_ids = [nid for nid in node_ids if self.graph.has_node(nid)]
        return self.graph.subgraph(valid_ids).copy()

    def summary(self) -> dict[str, Any]:
        """Return node and edge counts grouped by type/relation."""
        node_counts = Counter(
            data.get("node_type", "unknown") for _, data in self.graph.nodes(data=True)
        )
        edge_counts = Counter(
            data.get("relation", "unknown") for _, _, data in self.graph.edges(data=True)
        )
        return {
            "repo_path": self.repo_path,
            "total_nodes": self.graph.number_of_nodes(),
            "total_edges": self.graph.number_of_edges(),
            "nodes_by_type": dict(node_counts),
            "edges_by_relation": dict(edge_counts),
        }

    def save(self, file_path: str | Path) -> Path:
        """Persist the knowledge graph to a clean, portable JSON file."""
        path = Path(file_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "repo_path": self.repo_path,
            "nodes": [
                {"id": nid, **attrs} for nid, attrs in self.graph.nodes(data=True)
            ],
            "edges": [
                {"source": u, "target": v, **attrs}
                for u, v, attrs in self.graph.edges(data=True)
            ],
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, file_path: str | Path) -> CodeKnowledgeGraph:
        """Load a previously saved knowledge graph from JSON."""
        path = Path(file_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        kg = cls(repo_path=payload.get("repo_path", ""))
        for node in payload.get("nodes", []):
            attrs = dict(node)
            nid = attrs.pop("id")
            kg.graph.add_node(nid, **attrs)
        for edge in payload.get("edges", []):
            attrs = dict(edge)
            src = attrs.pop("source")
            dst = attrs.pop("target")
            kg.graph.add_edge(src, dst, **attrs)
        return kg


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".")
    parsed = parse_repository(target)

    kg = CodeKnowledgeGraph()
    kg.build_from_parsed_repo(parsed)

    # Save & reload check
    out_file = GRAPHS_DIR / "test_graph.json"
    kg.save(out_file)
    reloaded = CodeKnowledgeGraph.load(out_file)

    stats = reloaded.summary()
    print(f"\nKnowledge Graph Built & Reloaded: {out_file}")
    print(f"Nodes: {stats['total_nodes']} -> {stats['nodes_by_type']}")
    print(f"Edges: {stats['total_edges']} -> {stats['edges_by_relation']}")

    print("\n--- Discovered IMPORTS & CALLS Edges ---")
    for u, v, data in reloaded.graph.edges(data=True):
        if data["relation"] in ("IMPORTS", "CALLS"):
            print(f"  [{data['relation']:7s}] {u}  -->  {v}")

    # Demo 1-hop traversal if parse_repository exists in the target repo
    demo_seed = "src/parser/ast_parser.py::parse_repository"
    if reloaded.graph.has_node(demo_seed):
        print(f"\n--- 1-Hop Graph Expansion from '{demo_seed}' ---")
        for item in reloaded.get_neighbors([demo_seed], hops=1):
            print(f"  hop={item['hop']} ({item['via_relation']:10s}) {item['node_id']}")

def _ingest_explicit_parsed_edges(graph: Any, parsed_repo: Any) -> None:
    """Add explicit edges (e.g. from polyglot_parser) onto the NetworkX graph."""
    path_to_file_nid: dict[str, str] = {}
    for nid, attrs in graph.nodes(data=True):
        fp = str(attrs.get("file_path") or "").replace("\\", "/").lstrip("./").strip()
        ntype = str(attrs.get("node_type") or "").lower()
        if fp and (ntype in ("file", "module") or fp not in path_to_file_nid):
            path_to_file_nid[fp] = str(nid)

    def _resolve_nid(raw_id: Any) -> str | None:
        if not raw_id:
            return None
        s = str(raw_id)
        if s in graph:
            return s
        norm = s.replace("\\", "/").lstrip("./").strip()
        if norm in graph:
            return norm
        if norm in path_to_file_nid:
            return path_to_file_nid[norm]
        return None

    for edge in getattr(parsed_repo, "edges", None) or []:
        if isinstance(edge, tuple) and len(edge) >= 2:
            raw_src, raw_dst = edge[0], edge[1]
            rel = edge[2] if len(edge) >= 3 else "CALLS"
        elif isinstance(edge, dict):
            raw_src = edge.get("source") or edge.get("src") or edge.get("from_id")
            raw_dst = edge.get("target") or edge.get("dst") or edge.get("to_id")
            rel = edge.get("relation") or edge.get("edge_type") or "CALLS"
        else:
            raw_src = getattr(edge, "source", None) or getattr(edge, "src", None) or getattr(edge, "from_id", None)
            raw_dst = getattr(edge, "target", None) or getattr(edge, "dst", None) or getattr(edge, "to_id", None)
            rel = getattr(edge, "relation", None) or getattr(edge, "edge_type", None) or "CALLS"
        src = _resolve_nid(raw_src)
        dst = _resolve_nid(raw_dst)
        if src and dst and src != dst and not graph.has_edge(src, dst):
            graph.add_edge(src, dst, relation=str(rel).upper())
