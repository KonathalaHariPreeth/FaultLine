from __future__ import annotations

import asyncio
import gc
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from src.context_bundler import build_review_dossier, render_dossier_markdown
from src.llm.auto_patcher import apply_and_verify_patch
from src.llm.generator import list_local_models
from src.llm.repo_scanner import (
    BugFinding,
    _normalize_rel_path,
    detect_git_changed_files,
    extract_nx_graph,
    is_logic_code_file,
    is_test_file,
    list_scannable_files,
    rank_files_by_risk,
    run_full_repo_scan,
)
from src.retrieval.blast_radius import compute_blast_radius, resolve_target_seeds

ROOT_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = ROOT_DIR / "web"
RECENT_REPOS_FILE = ROOT_DIR / ".faultline_recent.json"


class LoadRepoRequest(BaseModel):
    repo_path: str


class PatchApplyRequest(BaseModel):
    file_path: str
    diff_patch: str
    dry_run: bool = False


class BundleRequest(BaseModel):
    mode: str = "diff"
    base_ref: str = "HEAD"
    files: list[str] | None = None
    top: int = 5
    agent_mode: bool = False


class AskRequest(BaseModel):
    query: str
    mode: str = "graphrag"
    model: str | None = None
    vector_top_k: int = 6
    hops: int = 2
    top_n: int = 5
    use_llm: bool = True
    think: bool = False


class BenchmarkRequest(BaseModel):
    top_n: int = 5
    hops: int = 2


def _load_recent_repos() -> list[str]:
    if not RECENT_REPOS_FILE.exists():
        return []
    try:
        data = json.loads(RECENT_REPOS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [str(p) for p in data if Path(str(p)).is_dir()]
    except Exception:
        pass
    return []


def _record_recent_repo(path: Path) -> None:
    resolved = str(path.resolve())
    items = [p for p in _load_recent_repos() if p.lower() != resolved.lower()]
    items.insert(0, resolved)
    try:
        RECENT_REPOS_FILE.write_text(json.dumps(items[:10], indent=2), encoding="utf-8")
    except Exception:
        pass


def _open_native_folder_dialog(initial_dir: Path) -> str:
    """Open a topmost native OS folder picker in an isolated subprocess (never freezes uvicorn)."""
    script = (
        "import sys, tkinter as tk; from tkinter import filedialog; "
        "r = tk.Tk(); r.withdraw(); r.attributes('-topmost', True); "
        "p = filedialog.askdirectory(initialdir=sys.argv[1], title='Select Repository Folder'); "
        "print(p or ''); r.destroy()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(initial_dir)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "Could not open folder picker dialog.")
    return proc.stdout.strip()

class _ScanCancelled(Exception):
    pass


def _ollama_request(path: str, payload: dict[str, Any] | None = None, timeout: float = 1.5) -> dict[str, Any]:
    url = f"http://127.0.0.1:11434{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace").strip()
        return json.loads(raw) if raw else {}


def _ensure_ollama_running() -> bool:
    try:
        _ollama_request("/api/tags", timeout=0.8)
        return True
    except Exception:
        pass

    ollama_bin = shutil.which("ollama")
    if not ollama_bin:
        return False
    try:
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
        subprocess.Popen(
            [ollama_bin, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except Exception:
        return False

    for _ in range(12):
        time.sleep(0.25)
        try:
            _ollama_request("/api/tags", timeout=0.5)
            return True
        except Exception:
            continue
    return False


def _fetch_ollama_models(auto_start: bool = True) -> tuple[bool, list[str]]:
    """Return (ollama_running, model_names) directly from Ollama HTTP API."""
    if auto_start:
        _ensure_ollama_running()
    try:
        data = _ollama_request("/api/tags", timeout=1.5)
        names = [
            str(m.get("name") or m.get("model") or "").strip()
            for m in (data.get("models") or [])
            if (m.get("name") or m.get("model"))
        ]
        return True, names
    except Exception:
        return False, []


def _unload_ollama_models() -> None:
    """Immediately release any loaded Ollama models from RAM/VRAM."""
    try:
        ps = _ollama_request("/api/ps", timeout=1.0)
        for m in ps.get("models") or []:
            name = m.get("name") or m.get("model")
            if name:
                try:
                    _ollama_request("/api/generate", {"model": name, "keep_alive": 0}, timeout=2.0)
                except Exception:
                    pass
    except Exception:
        pass

class StudioState:
    def __init__(self, initial_repo: str | Path = ".") -> None:
        self._lock = threading.RLock()
        self.repo_path: Path = Path(initial_repo).resolve()
        self.repo_state: dict[str, Any] | None = None
        self._ranked_cache: list[tuple[str, float]] | None = None
        self._file_metrics_cache: dict[str, dict[str, Any]] = {}
        self._models_cache: list[str] = []
        self._models_ts: float = 0.0
        self._embedder: Any = None
        self._reranker: Any = None
        self._retriever: Any = None
        self._benchmark_retriever: Any = None
        _record_recent_repo(self.repo_path)

    def _clear_repo_caches(self) -> None:
        self._ranked_cache = None
        self._file_metrics_cache.clear()
        self._retriever = None

    def ensure_loaded(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if self.repo_state is None or force:
                from cli import load_repo_state

                self.repo_state = load_repo_state(self.repo_path)
                self._clear_repo_caches()
            return self.repo_state

    def get_ranked_files(self) -> list[tuple[str, float]]:
        with self._lock:
            repo_state = self.ensure_loaded()
            if self._ranked_cache is None:
                self._ranked_cache = rank_files_by_risk(repo_state, include_non_code=False)
            return self._ranked_cache

    def get_file_metric(self, fpath: str, risk_score: int) -> dict[str, Any]:
        norm = _normalize_rel_path(fpath)
        with self._lock:
            cached = self._file_metrics_cache.get(norm)
            if cached is not None:
                return cached
            repo_state = self.ensure_loaded()
            blast = compute_blast_radius(repo_state, target=norm, max_depth=3, include_imports=True)
            item = {
                "file_path": norm,
                "risk_score": risk_score,
                "blast_risk": blast.risk_level if not blast.error else "Low",
                "caller_count": len(blast.impacted_nodes) if not blast.error else 0,
                "impacted_files": len(blast.impacted_files) if not blast.error else 0,
            }
            self._file_metrics_cache[norm] = item
            return item

    def get_models(self, ttl_sec: float = 15.0) -> list[str]:
        now = time.monotonic()
        if self._models_cache and (now - self._models_ts) < ttl_sec:
            return self._models_cache
        running, models = _fetch_ollama_models(auto_start=True)
        if running and models:
            self._models_cache = models
            self._models_ts = now
            return models
        try:
            fallback = list_local_models()
            if fallback:
                self._models_cache = fallback
                self._models_ts = now
                return fallback
        except Exception:
            pass
        return []

    def _ensure_ml_models(self) -> tuple[Any, Any]:
        with self._lock:
            if self._embedder is None or self._reranker is None:
                os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
                import torch
                from sentence_transformers import CrossEncoder, SentenceTransformer
                from config import (
                    EMBEDDING_DEVICE,
                    EMBEDDING_MODEL_NAME,
                    RERANKER_DEVICE,
                    RERANKER_MODEL_NAME,
                )
                from src.retrieval.reranker import CodeReranker

                def _resolve_device(dev: str | None) -> str:
                    val = (dev or "").strip().lower()
                    if not val or val == "auto":
                        return "cuda" if torch.cuda.is_available() else "cpu"
                    return val

                emb_dev = _resolve_device(EMBEDDING_DEVICE)
                rerank_dev = _resolve_device(RERANKER_DEVICE)

                if self._embedder is None:
                    self._embedder = SentenceTransformer(
                        EMBEDDING_MODEL_NAME, device=emb_dev
                    )
                if self._reranker is None:
                    ce = CrossEncoder(
                        RERANKER_MODEL_NAME, device=rerank_dev, max_length=256
                    )
                    self._reranker = CodeReranker(model=ce)
            return self._embedder, self._reranker

    def _build_retriever_for_dir(self, repo_dir: Path) -> Any:
        from src.graph.knowledge_graph import CodeKnowledgeGraph
        from src.parser.ast_parser import parse_repository
        from src.retrieval.hybrid_retriever import HybridCodeRetriever
        from src.retrieval.vector_store import CodeVectorStore, make_collection_name

        embedder, reranker = self._ensure_ml_models()
        parsed = parse_repository(repo_dir)
        kg = CodeKnowledgeGraph(repo_path=str(repo_dir))
        kg.build_from_parsed_repo(parsed)
        col_name = make_collection_name(parsed.repo_path)
        vector_store = CodeVectorStore(collection_name=col_name, embedder=embedder)
        vector_store.index_parsed_repo(parsed, reset=False)
        return HybridCodeRetriever(
            vector_store=vector_store,
            knowledge_graph=kg,
            reranker=reranker,
        )

    def get_retriever(self) -> Any:
        with self._lock:
            if self._retriever is None:
                self._retriever = self._build_retriever_for_dir(self.repo_path)
            return self._retriever

    def get_benchmark_retriever(self) -> Any:
        with self._lock:
            if self._benchmark_retriever is None:
                from src.evaluation.benchmark import ensure_sample_repo

                sample_dir = ensure_sample_repo()
                self._benchmark_retriever = self._build_retriever_for_dir(sample_dir)
            return self._benchmark_retriever

    def release_heavy_models(self) -> None:
        with self._lock:
            self._retriever = None
            self._benchmark_retriever = None
            self._embedder = None
            self._reranker = None
            self.repo_state = None

    def switch_repo(self, new_path: str | Path) -> dict[str, Any]:
        raw = str(new_path).strip().strip('"').strip("'")
        if raw.lower().startswith("github.com/"):
            raw = "https://" + raw

        if re.match(r"^https?://", raw, re.IGNORECASE):
            clean_url = raw.split("?", 1)[0].split("#", 1)[0].rstrip("/")
            gh_match = re.match(
                r"^(https?://(?:www\.)?github\.com/[^/]+/[^/]+?)(?:\.git)?(?:/(?:tree|blob|commits|issues|pull)/.*)?$",
                clean_url,
                re.IGNORECASE,
            )
            clone_url = gh_match.group(1) + ".git" if gh_match else clean_url

            parts = [p for p in clone_url.rstrip("/").removesuffix(".git").split("/") if p]
            raw_slug = "_".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "repo")
            slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_slug).strip(".") or "cloned_repo"

            clone_root = (ROOT_DIR / "cloned_repos").resolve()
            clone_root.mkdir(parents=True, exist_ok=True)
            target = clone_root / slug

            has_files = target.is_dir() and any(p.name != ".git" for p in target.iterdir())
            if target.exists() and not has_files:
                shutil.rmtree(target, ignore_errors=True)

            if not target.exists():
                env = os.environ.copy()
                env["GIT_TERMINAL_PROMPT"] = "0"
                proc = subprocess.run(
                    ["git", "clone", "--depth", "1", clone_url, str(target)],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=120,
                )
                if proc.returncode != 0:
                    shutil.rmtree(target, ignore_errors=True)
                    err = (proc.stderr or proc.stdout or "").strip()
                    raise RuntimeError(err or f"Failed to clone {clone_url}")
        else:
            target = Path(raw).resolve()
            if not target.exists():
                raise FileNotFoundError(f"Repository path not found: {target}")

        with self._lock:
            from cli import load_repo_state

            self.repo_path = target
            self.repo_state = load_repo_state(target)
            self._clear_repo_caches()
            _record_recent_repo(target)
            return self.repo_state


def _serialize_graph_for_cytoscape(
    repo_state: dict[str, Any],
    focus: str | None = None,
    depth: int = 4,
    max_nodes: int = 75,
) -> dict[str, Any]:
    """Convert the NetworkX code graph (or a focused blast-radius view) into Cytoscape elements."""
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return {"elements": [], "blast": None, "total_graph_nodes": 0, "total_graph_edges": 0}

    blast_dict: dict[str, Any] | None = None
    seed_set: set[str] = set()
    hop_map: dict[str, int] = {}

    if focus:
        blast = compute_blast_radius(repo_state, target=focus, max_depth=depth, include_imports=True)
        blast_dict = blast.to_dict()
        seed_set = set(blast.seed_nodes)
        for item in blast.impacted_nodes:
            hop_map[item.node_id] = item.hop

    if focus and (seed_set or hop_map):
        selected_ids = set(seed_set) | set(hop_map.keys())
        for sid in list(seed_set):
            if sid in graph:
                for _, dst, edata in graph.out_edges(sid, data=True):
                    if edata.get("relation") in ("CALLS", "IMPORTS"):
                        selected_ids.add(dst)
        if len(selected_ids) > 110:
            ordered = list(seed_set) + sorted(hop_map.keys(), key=lambda nid: hop_map[nid])
            selected_ids = set(ordered[:110])
    else:
        ranked_nodes = sorted(
            graph.nodes(data=True),
            key=lambda kv: (
                0 if kv[1].get("node_type") in ("function", "method", "class") else 1,
                -(graph.in_degree(kv[0]) + graph.out_degree(kv[0])),
            ),
        )
        selected_ids = {nid for nid, _ in ranked_nodes[:max_nodes]}

    elements: list[dict[str, Any]] = []
    for nid in selected_ids:
        if nid not in graph:
            continue
        attrs = graph.nodes[nid]
        role = "normal"
        hop = None
        if nid in seed_set:
            role = "seed"
            hop = 0
        elif nid in hop_map:
            hop = hop_map[nid]
            role = "hop1" if hop == 1 else "hop2plus"

        elements.append(
            {
                "data": {
                    "id": str(nid),
                    "label": str(attrs.get("name") or Path(str(nid)).name),
                    "file_path": _normalize_rel_path(str(attrs.get("file_path") or "")),
                    "node_type": str(attrs.get("node_type") or "symbol"),
                    "start_line": int(attrs.get("start_line") or 1),
                    "end_line": int(attrs.get("end_line") or 1),
                    "role": role,
                    "hop": hop,
                    "degree": int(graph.in_degree(nid) + graph.out_degree(nid)),
                }
            }
        )

    edge_idx = 0
    for src, dst, edata in graph.edges(data=True):
        if src in selected_ids and dst in selected_ids and src != dst:
            rel = str(edata.get("relation") or "CALLS").upper()
            if rel == "DEFINES" and focus:
                continue
            edge_idx += 1
            is_blast_edge = (src in hop_map or src in seed_set) and (dst in seed_set or dst in hop_map)
            elements.append(
                {
                    "data": {
                        "id": f"e{edge_idx}",
                        "source": str(src),
                        "target": str(dst),
                        "relation": rel,
                        "impacted": is_blast_edge,
                    }
                }
            )

    return {
        "elements": elements,
        "blast": blast_dict,
        "total_graph_nodes": graph.number_of_nodes(),
        "total_graph_edges": graph.number_of_edges(),
    }


_NN_EDGE_COLORS = {
    "CALLS": "#f97316",
    "IMPORTS": "#38bdf8",
    "DEFINES": "#64748b",
    "SEMANTIC": "#38bdf8",
    "RERANK": "#a78bfa",
}

_NN_TYPE_COLOR = {
    "file": "#38bdf8",
    "class": "#a78bfa",
    "function": "#f59e0b",
    "method": "#10b981",
}

_NN_TYPE_BADGE = {
    "file": "F",
    "class": "C",
    "function": "fn",
    "method": "m",
}


def _nn_barycenter_sort(
    nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_layer: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for n in nodes:
        by_layer[n["layer"]].append(n)

    neighbors: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        neighbors[e["source"]].append(e["target"])
        neighbors[e["target"]].append(e["source"])

    sorted_layers = sorted(by_layer.keys())
    pos_index: dict[str, float] = {}
    for layer in sorted_layers:
        by_layer[layer].sort(key=lambda x: (x.get("isolated", False), x["label"]))
        for idx, n in enumerate(by_layer[layer]):
            pos_index[n["id"]] = float(idx)

    for _ in range(3):
        for layer in sorted_layers:
            def avg_nbr(node: dict[str, Any]) -> tuple[bool, float, str]:
                nbrs = [pos_index[nb] for nb in neighbors.get(node["id"], []) if nb in pos_index]
                score = sum(nbrs) / len(nbrs) if nbrs else 9999.0
                return (node.get("isolated", False), score, node["label"])

            by_layer[layer].sort(key=avg_nbr)
            for idx, n in enumerate(by_layer[layer]):
                pos_index[n["id"]] = float(idx)

    ordered: list[dict[str, Any]] = []
    for layer in sorted_layers:
        ordered.extend(by_layer[layer])
    return ordered


def _serialize_graph_for_nn(
    repo_state: dict[str, Any],
    focus: str | None = None,
    depth: int = 4,
    max_nodes: int = 65,
) -> dict[str, Any]:
    """Build the exact HTML5 Canvas neural graph payload used in src/ui/nn_graph.py."""
    graph = extract_nx_graph(repo_state)
    if graph is None or graph.number_of_nodes() == 0:
        return {
            "mode": "repo",
            "layer_labels": ["FILES", "ENTRYPOINTS & CLASSES", "CORE METHODS", "HELPERS"],
            "nodes": [],
            "edges": [],
            "blast_mode": False,
            "blast_depth": max(1, int(depth)),
            "initial_blast_id": None,
            "initial_seed_ids": [],
        }

    seed_ids: list[str] = []
    if focus:
        blast = compute_blast_radius(repo_state, target=focus, max_depth=depth, include_imports=True)
        seed_ids = list(blast.seed_nodes)
        selected_ids = set(seed_ids) | {item.node_id for item in blast.impacted_nodes}
        for sid in list(seed_ids):
            if sid in graph:
                for _, dst, edata in graph.out_edges(sid, data=True):
                    if str(edata.get("relation", "")).upper() in ("CALLS", "IMPORTS", "DEFINES"):
                        selected_ids.add(dst)
        norm_focus = _normalize_rel_path(focus)
        for nid, attrs in graph.nodes(data=True):
            if attrs.get("node_type") == "file" and _normalize_rel_path(str(attrs.get("file_path") or nid)) == norm_focus:
                selected_ids.add(nid)
                if nid not in seed_ids:
                    seed_ids.insert(0, nid)
        if len(selected_ids) > 95:
            ordered = list(seed_ids) + [item.node_id for item in blast.impacted_nodes]
            selected_ids = set(ordered[:95])
        subgraph = graph.subgraph(selected_ids).copy()
    else:
        ranked_nodes = sorted(
            graph.nodes(data=True),
            key=lambda kv: (
                0 if (graph.in_degree(kv[0]) + graph.out_degree(kv[0])) > 0 else 1,
                -(graph.in_degree(kv[0]) + graph.out_degree(kv[0])),
            ),
        )
        selected_ids = {nid for nid, _ in ranked_nodes[:max_nodes]}
        subgraph = graph.subgraph(selected_ids).copy()

    has_files = any(attrs.get("node_type") == "file" for _, attrs in subgraph.nodes(data=True))
    offset = 1 if has_files else 0
    layer_labels = (["FILES"] if has_files else []) + [
        "ENTRYPOINTS & CLASSES",
        "CORE METHODS",
        "HELPERS",
    ]

    call_in = {nid: 0 for nid in subgraph.nodes()}
    call_out = {nid: 0 for nid in subgraph.nodes()}
    for u, v, attrs in subgraph.edges(data=True):
        if str(attrs.get("relation", "")).upper() == "CALLS":
            call_out[u] += 1
            call_in[v] += 1

    payload_nodes: list[dict[str, Any]] = []
    for nid, attrs in subgraph.nodes(data=True):
        ntype = str(attrs.get("node_type") or "function")
        deg = subgraph.degree(nid)
        is_isolated = deg == 0

        if ntype == "file":
            layer = 0
        elif ntype == "class":
            layer = offset
        elif ntype == "method":
            layer = offset + 1
        else:
            if call_out[nid] > 0 and call_in[nid] == 0:
                layer = offset
            elif call_in[nid] > 0 and call_out[nid] == 0:
                layer = offset + 2
            elif call_in[nid] > 0 and call_out[nid] > 0:
                layer = offset + 1
            else:
                layer = offset + 2

        fpath = _normalize_rel_path(str(attrs.get("file_path") or ""))
        short_file = fpath.split("/")[-1] if fpath else ntype
        color = "#38bdf8" if (ntype == "function" and layer == offset) else _NN_TYPE_COLOR.get(ntype, "#94a3b8")
        start_line = int(attrs.get("start_line") or 1)
        end_line = int(attrs.get("end_line") or start_line)

        payload_nodes.append(
            {
                "id": str(nid),
                "label": str(attrs.get("name") or nid),
                "sub_label": f"{ntype} · {short_file}",
                "full_id": str(nid),
                "role": ntype.title(),
                "node_type": ntype,
                "file_path": fpath,
                "start_line": start_line,
                "lines": f"L{start_line}-L{end_line}",
                "signature": str(attrs.get("signature") or ""),
                "score_line": f"Connections: {deg}" if deg else "",
                "layer": layer,
                "color": color,
                "badge": _NN_TYPE_BADGE.get(ntype, ""),
                "is_top": deg >= 4,
                "isolated": is_isolated,
            }
        )

    payload_edges: list[dict[str, Any]] = []
    for u, v, attrs in subgraph.edges(data=True):
        if u == v:
            continue
        rel = str(attrs.get("relation") or "CALLS").upper()
        payload_edges.append(
            {
                "source": str(u),
                "target": str(v),
                "label": rel,
                "relation": rel,
                "color": _NN_EDGE_COLORS.get(rel, "#94a3b8"),
                "dashed": rel == "IMPORTS",
            }
        )

    payload_nodes = _nn_barycenter_sort(payload_nodes, payload_edges)

    initial_blast_id: str | None = None
    if focus:
        if seed_ids:
            file_seeds = [s for s in seed_ids if s in subgraph and subgraph.nodes[s].get("node_type") == "file"]
            initial_blast_id = str(file_seeds[0] if file_seeds else seed_ids[0])
        else:
            resolved = resolve_target_seeds(subgraph, focus)
            if resolved:
                initial_blast_id = str(resolved[0])

    return {
        "mode": "repo",
        "layer_labels": layer_labels,
        "nodes": payload_nodes,
        "edges": payload_edges,
        "blast_mode": bool(initial_blast_id),
        "blast_depth": max(1, int(depth)),
        "initial_blast_id": initial_blast_id,
        "initial_seed_ids": [str(s) for s in seed_ids if s in subgraph],
    }


def _serialize_query_for_nn(
    graph: Any,
    retrieval: Any,
    query_label: str = "",
) -> dict[str, Any]:
    """Build Query-Mode payload (INPUT QUERY -> VECTOR SEEDS -> GRAPH HOPS -> TOP-N CONTEXT)."""
    seed_list = list(getattr(retrieval, "seed_ids", []) or [])
    expanded_list = list(getattr(retrieval, "expanded_ids", []) or [])
    contexts = list(getattr(retrieval, "contexts", []) or [])

    seed_set = set(seed_list)
    top_ids = [str(c["node_id"]) for c in contexts if isinstance(c, dict) and c.get("node_id")]
    top_rank = {nid: idx + 1 for idx, nid in enumerate(top_ids)}
    scores_map = {str(c["node_id"]): c for c in contexts if isinstance(c, dict) and c.get("node_id")}

    wanted = [nid for nid in (seed_list + expanded_list + top_ids) if graph is not None and nid in graph]
    selected = list(dict.fromkeys(wanted))[:60]
    subgraph = graph.subgraph(selected).copy() if (graph is not None and selected) else None

    payload_nodes: list[dict[str, Any]] = [
        {
            "id": "__QUERY__",
            "label": "Query Prompt",
            "sub_label": "bge-small-en-v1.5",
            "full_id": query_label or "User Question / Bug Report",
            "role": "Input Embedding",
            "node_type": "synthetic",
            "file_path": "",
            "start_line": 1,
            "lines": "",
            "signature": "",
            "score_line": "",
            "layer": 0,
            "color": "#38bdf8",
            "badge": "Q",
            "is_top": False,
            "isolated": False,
        },
        {
            "id": "__OUTPUT__",
            "label": "LLM Context",
            "sub_label": f"Top-{len(top_rank)} re-ranked",
            "full_id": "Re-Ranked Contexts -> Local Ollama LLM",
            "role": "Cross-Encoder Output",
            "node_type": "synthetic",
            "file_path": "",
            "start_line": 1,
            "lines": "",
            "signature": "",
            "score_line": f"Top-{len(top_rank)} contexts selected",
            "layer": 3,
            "color": "#a78bfa",
            "badge": "LLM",
            "is_top": True,
            "isolated": False,
        },
    ]
    payload_edges: list[dict[str, Any]] = []

    if subgraph is not None:
        for nid, attrs in subgraph.nodes(data=True):
            nid_str = str(nid)
            is_seed = nid_str in seed_set
            rank = top_rank.get(nid_str)
            sc = scores_map.get(nid_str, {})
            parts = []
            if sc.get("rerank_score") is not None:
                parts.append(f"Rerank: {float(sc['rerank_score']):.3f}")
            if sc.get("vector_score") is not None:
                parts.append(f"Vector: {float(sc['vector_score']):.3f}")
            if rank is not None:
                parts.append(f"Rank #{rank}")

            ntype = str(attrs.get("node_type") or "function")
            fpath = _normalize_rel_path(str(attrs.get("file_path") or ""))
            short_file = fpath.split("/")[-1] if fpath else ntype
            start_line = int(attrs.get("start_line") or 1)
            end_line = int(attrs.get("end_line") or start_line)

            payload_nodes.append(
                {
                    "id": nid_str,
                    "label": str(attrs.get("name") or nid_str),
                    "sub_label": f"{'Seed' if is_seed else 'Hop 1+'} ? {short_file}",
                    "full_id": nid_str,
                    "role": "Vector Seed (Hop 0)" if is_seed else "Graph-Discovered (Hop 1+)",
                    "node_type": ntype,
                    "file_path": fpath,
                    "start_line": start_line,
                    "lines": f"L{start_line}-L{end_line}",
                    "signature": str(attrs.get("signature") or ""),
                    "score_line": " | ".join(parts),
                    "layer": 1 if is_seed else 2,
                    "color": "#f59e0b" if is_seed else "#10b981",
                    "badge": f"#{rank}" if rank else _NN_TYPE_BADGE.get(ntype, ""),
                    "is_top": rank is not None,
                    "isolated": False,
                }
            )

            if is_seed:
                payload_edges.append(
                    {
                        "source": "__QUERY__",
                        "target": nid_str,
                        "label": "EMBED",
                        "relation": "SEMANTIC",
                        "color": _NN_EDGE_COLORS["SEMANTIC"],
                        "dashed": False,
                    }
                )
            if rank is not None:
                payload_edges.append(
                    {
                        "source": nid_str,
                        "target": "__OUTPUT__",
                        "label": f"#{rank}",
                        "relation": "RERANK",
                        "color": _NN_EDGE_COLORS["RERANK"],
                        "dashed": False,
                    }
                )

        for u, v, attrs in subgraph.edges(data=True):
            if u == v:
                continue
            rel = str(attrs.get("relation") or "CALLS").upper()
            payload_edges.append(
                {
                    "source": str(u),
                    "target": str(v),
                    "label": rel,
                    "relation": rel,
                    "color": _NN_EDGE_COLORS.get(rel, "#94a3b8"),
                    "dashed": rel == "IMPORTS",
                }
            )

    payload_nodes = _nn_barycenter_sort(payload_nodes, payload_edges)
    return {
        "mode": "query",
        "layer_labels": ["INPUT QUERY", "VECTOR SEEDS", "GRAPH HOPS", "TOP-N CONTEXT"],
        "nodes": payload_nodes,
        "edges": payload_edges,
        "blast_mode": False,
        "blast_depth": 4,
        "initial_blast_id": None,
        "initial_seed_ids": [],
    }


def create_app(initial_repo: str | Path = ".") -> FastAPI:
    app = FastAPI(title="FaultLine Studio", version="0.5.2")
    state = StudioState(initial_repo)

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

    @app.get("/")
    def serve_index() -> FileResponse:
        index_file = WEB_DIR / "index.html"
        if not index_file.exists():
            raise HTTPException(status_code=404, detail=f"Frontend not found at {index_file}")
        return FileResponse(str(index_file))

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        graph = extract_nx_graph(repo_state)
        models = state.get_models()
        diff_info = detect_git_changed_files(repo_state, base_ref="HEAD", include_untracked=True)
        return {
            "repo_path": str(state.repo_path),
            "nodes": graph.number_of_nodes() if graph else 0,
            "edges": graph.number_of_edges() if graph else 0,
            "models": models,
            "is_git_repo": bool(diff_info.get("is_git_repo")),
            "changed_count": len(diff_info.get("matched_scannable") or []),
        }

    @app.get("/api/repos/presets")
    def api_repo_presets() -> dict[str, Any]:
        seen: set[str] = set()
        presets: list[dict[str, str]] = []

        def _add(p: Path, group: str) -> None:
            try:
                rp = p.resolve()
            except OSError:
                return
            key = str(rp).lower()
            if key in seen or not rp.is_dir():
                return
            seen.add(key)
            presets.append({"label": f"{rp.name} ({group})", "path": str(rp), "group": group})

        _add(state.repo_path, "active")
        for rec in _load_recent_repos():
            _add(Path(rec), "recent")

        clone_root = ROOT_DIR / "cloned_repos"
        if clone_root.is_dir():
            for child in sorted(clone_root.iterdir()):
                if child.is_dir():
                    _add(child, "cloned")

        parent = state.repo_path.parent
        if parent.is_dir() and parent != state.repo_path:
            try:
                for child in sorted(parent.iterdir()):
                    if len(presets) >= 18:
                        break
                    if child.is_dir() and not child.name.startswith(".") and (child / ".git").exists():
                        _add(child, "local")
            except OSError:
                pass

        return {"current": str(state.repo_path), "presets": presets}

    @app.post("/api/repos/browse")
    def api_browse_repo() -> dict[str, Any]:
        try:
            start_dir = state.repo_path.parent if state.repo_path.parent.exists() else state.repo_path
            chosen = _open_native_folder_dialog(start_dir)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        if not chosen:
            return {"cancelled": True, "path": ""}
        return {"cancelled": False, "path": str(Path(chosen).resolve())}

    @app.post("/api/repo/load")
    def api_load_repo(req: LoadRepoRequest) -> dict[str, Any]:
        try:
            repo_state = state.switch_repo(req.repo_path)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        graph = extract_nx_graph(repo_state)
        return {
            "ok": True,
            "repo_path": str(state.repo_path),
            "nodes": graph.number_of_nodes() if graph else 0,
            "edges": graph.number_of_edges() if graph else 0,
        }

    @app.get("/api/files")
    def api_files(
        mode: str = Query("smart", pattern="^(diff|smart|all)$"),
        base_ref: str = Query("HEAD"),
        include_tests: bool = Query(False),
    ) -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        ranked = state.get_ranked_files()
        risk_map = {_normalize_rel_path(fp): int(score) for fp, score in ranked}

        if mode == "diff":
            diff_info = detect_git_changed_files(repo_state, base_ref=base_ref, include_untracked=True)
            raw_files = [_normalize_rel_path(f) for f in (diff_info.get("matched_scannable") or [])]
            filtered = [
                f for f in raw_files if is_logic_code_file(f) and (include_tests or not is_test_file(f))
            ]
            error = diff_info.get("error")
        elif mode == "all":
            all_scannable = [_normalize_rel_path(fp) for fp in list_scannable_files(repo_state)]
            filtered = [
                f for f in all_scannable if is_logic_code_file(f) and (include_tests or not is_test_file(f))
            ]
            error = None
        else:
            filtered = [
                _normalize_rel_path(fp)
                for fp, _ in ranked
                if include_tests or not is_test_file(fp)
            ][:20]
            if not filtered:
                all_scannable = [_normalize_rel_path(fp) for fp in list_scannable_files(repo_state)]
                filtered = [
                    f for f in all_scannable if is_logic_code_file(f) and (include_tests or not is_test_file(f))
                ][:20]
            error = None

        items = [state.get_file_metric(fpath, risk_map.get(fpath, 0)) for fpath in filtered]
        items.sort(key=lambda x: (-x["risk_score"], -x["caller_count"], x["file_path"]))
        return {"mode": mode, "base_ref": base_ref, "files": items, "error": error}

    @app.get("/api/graph")
    def api_graph(
        focus: str | None = Query(None),
        depth: int = Query(4, ge=1, le=8),
    ) -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        return _serialize_graph_for_cytoscape(repo_state, focus=focus, depth=depth)

    @app.get("/api/nn-graph")
    def api_nn_graph(
        focus: str | None = Query(None),
        depth: int = Query(4, ge=1, le=8),
    ) -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        return _serialize_graph_for_nn(repo_state, focus=focus, depth=depth)

    @app.get("/api/file")
    def api_file(path: str = Query(...)) -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        rel = _normalize_rel_path(path)
        full = (state.repo_path / rel).resolve()
        try:
            full.relative_to(state.repo_path)
        except ValueError as exc:
            raise HTTPException(status_code=403, detail="Path outside repository root.") from exc
        if not full.is_file():
            raise HTTPException(status_code=404, detail=f"File not found: {rel}")

        code = full.read_text(encoding="utf-8", errors="replace")
        blast = compute_blast_radius(repo_state, target=rel, max_depth=4, include_imports=True)
        return {
            "file_path": rel,
            "code": code,
            "line_count": len(code.splitlines()),
            "blast": blast.to_dict(),
        }

    @app.get("/api/scan/stream")
    def api_scan_stream(
        request: Request,
        model: str | None = Query(None),
        mode: str = Query("file", pattern="^(file|diff|smart)$"),
        target: str | None = Query(None),
        base_ref: str = Query("HEAD"),
        top: int = Query(5, ge=1, le=20),
        use_cache: bool = Query(True),
        use_graph: bool = Query(True),
    ) -> StreamingResponse:
        repo_state = state.ensure_loaded()

        async def event_stream():
            q: queue.Queue[dict[str, Any] | None] = queue.Queue()
            cancel_event = threading.Event()

            def _worker() -> None:
                try:
                    running, available = _fetch_ollama_models(auto_start=True)
                    if not running:
                        q.put({
                            "type": "error",
                            "message": "Ollama is not running on port 11434. Launch Ollama or run `ollama serve`.",
                        })
                        return
                    chosen_model = (model or "").strip() or (available[0] if available else "")
                    if not chosen_model:
                        q.put({
                            "type": "error",
                            "message": "Ollama is running, but no models are pulled. Run `ollama pull qwen2.5-coder:3b`.",
                        })
                        return

                    q.put({"type": "start", "model": chosen_model, "mode": mode})

                    if mode == "file" and target:
                        selected = [_normalize_rel_path(target)]
                        scan_tag = f"studio-file:{target}"
                    elif mode == "diff":
                        diff_info = detect_git_changed_files(
                            repo_state, base_ref=base_ref, include_untracked=True
                        )
                        if not diff_info.get("is_git_repo") or diff_info.get("error"):
                            q.put({
                                "type": "error",
                                "message": "Selected folder is not a Git repository (.git not found). Use File or Top 5 audit instead.",
                            })
                            return
                        selected = [
                            f
                            for f in (diff_info.get("matched_scannable") or [])
                            if is_logic_code_file(f) and not is_test_file(f)
                        ]
                        scan_tag = f"studio-diff:{base_ref}"
                    else:
                        ranked = state.get_ranked_files()
                        selected = [fp for fp, _ in ranked if not is_test_file(fp)][:top]
                        scan_tag = f"studio-smart:{top}"

                    if not selected:
                        q.put({
                            "type": "done",
                            "files_scanned": 0,
                            "chunks_scanned": 0,
                            "cache_hits": 0,
                            "duration_sec": 0.0,
                            "findings": [],
                            "errors": [],
                        })
                        return

                    def _on_progress(step: int, total: int, fpath: str, from_cache: bool) -> None:
                        if cancel_event.is_set():
                            raise _ScanCancelled()
                        q.put({
                            "type": "progress",
                            "step": step,
                            "total": total,
                            "file_path": _normalize_rel_path(fpath),
                            "cached": from_cache,
                        })

                    def _on_finding(batch: list[BugFinding]) -> None:
                        if cancel_event.is_set():
                            raise _ScanCancelled()
                        q.put({"type": "findings", "items": [b.__dict__ for b in batch]})

                    res = run_full_repo_scan(
                        repo_state=repo_state,
                        model_name=chosen_model,
                        selected_files=selected,
                        include_graph_context=use_graph,
                        use_cache=use_cache,
                        progress_cb=_on_progress,
                        finding_cb=_on_finding,
                        scan_mode=scan_tag,
                    )
                    if not cancel_event.is_set():
                        q.put({
                            "type": "done",
                            "model": res.model,
                            "files_scanned": res.files_scanned,
                            "chunks_scanned": res.chunks_scanned,
                            "cache_hits": res.cache_hits,
                            "duration_sec": res.duration_sec,
                            "findings": [b.__dict__ for b in res.findings],
                            "errors": res.errors,
                        })
                except _ScanCancelled:
                    pass
                except Exception as exc:
                    q.put({"type": "error", "message": str(exc)})
                finally:
                    q.put(None)

            threading.Thread(target=_worker, daemon=True).start()

            try:
                while True:
                    if await request.is_disconnected():
                        cancel_event.set()
                        break
                    try:
                        item = q.get_nowait()
                    except queue.Empty:
                        await asyncio.sleep(0.15)
                        continue
                    if item is None:
                        break
                    yield f"data: {json.dumps(item)}\n\n"
            finally:
                cancel_event.set()

        return StreamingResponse(event_stream(), media_type="text/event-stream")

    @app.post("/api/patch/apply")
    def api_apply_patch(req: PatchApplyRequest) -> dict[str, Any]:
        res = apply_and_verify_patch(
            repo_root=state.repo_path,
            file_path=req.file_path,
            diff_patch=req.diff_patch,
            dry_run=req.dry_run,
        )
        if res.verified and not req.dry_run:
            state.ensure_loaded(force=True)
        return {
            "applied": res.applied,
            "verified": res.verified,
            "reverted": res.reverted,
            "file_path": res.file_path,
            "message": res.message,
            "test_output": res.test_output,
        }

    @app.post("/api/bundle")
    def api_bundle(req: BundleRequest) -> dict[str, Any]:
        repo_state = state.ensure_loaded()
        dossier = build_review_dossier(
            repo_state=repo_state,
            mode="files" if req.files else req.mode,
            base_ref=req.base_ref,
            files=req.files,
            top=req.top,
        )
        return {
            "files_count": len(dossier.files),
            "overall_blast_risk": dossier.overall_blast_risk,
            "markdown": render_dossier_markdown(dossier, agent_mode=req.agent_mode),
        }

    @app.post("/api/ask")
    def api_ask(req: AskRequest) -> dict[str, Any]:
        query_text = req.query.strip()
        if not query_text:
            raise HTTPException(status_code=400, detail="Query cannot be empty.")

        mode = req.mode if req.mode in ("graphrag", "vector") else "graphrag"
        try:
            retriever = state.get_retriever()
            retrieval = retriever.retrieve(
                query=query_text,
                mode=mode,
                vector_top_k=max(1, min(20, req.vector_top_k)),
                hops=max(0, min(4, req.hops)),
                top_n=max(1, min(12, req.top_n)),
            )
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Retrieval failed: {exc}") from exc

        graph = getattr(getattr(retriever, "knowledge_graph", None), "graph", None)
        if graph is None:
            graph = extract_nx_graph(state.ensure_loaded())
        nn_graph = _serialize_query_for_nn(graph, retrieval, query_label=query_text)

        answer = ""
        thinking = ""
        chosen_model = ""
        latency_sec = 0.0
        llm_error = ""

        if req.use_llm:
            running, available = _fetch_ollama_models(auto_start=True)
            chosen_model = (req.model or "").strip() or (available[0] if available else "")
            if not running or not chosen_model:
                llm_error = "Ollama not available or no model installed ? showing retrieved GraphRAG contexts only."
            else:
                try:
                    from src.llm.generator import LocalCodeLLM

                    llm = LocalCodeLLM(model_name=chosen_model)
                    gen = llm.generate(query_text, retrieval, think=req.think)
                    answer = gen.answer
                    thinking = gen.thinking
                    latency_sec = round(float(gen.latency_sec), 2)
                except Exception as exc:
                    llm_error = f"Ollama generation failed: {exc}"

        compact_contexts = []
        for idx, c in enumerate(retrieval.contexts or [], start=1):
            if not isinstance(c, dict):
                continue
            compact_contexts.append(
                {
                    "rank": idx,
                    "node_id": str(c.get("node_id") or ""),
                    "name": str(c.get("name") or c.get("node_id") or ""),
                    "node_type": str(c.get("node_type") or "symbol"),
                    "file_path": _normalize_rel_path(str(c.get("file_path") or "")),
                    "start_line": int(c.get("start_line") or 1),
                    "end_line": int(c.get("end_line") or c.get("start_line") or 1),
                    "hop": int(c.get("hop") or 0),
                    "via_relation": str(c.get("via_relation") or "SEED"),
                    "vector_score": c.get("vector_score"),
                    "rerank_score": c.get("rerank_score"),
                    "signature": str(c.get("signature") or ""),
                }
            )

        return {
            "query": query_text,
            "mode": mode,
            "model": chosen_model,
            "answer": answer,
            "thinking": thinking,
            "llm_error": llm_error,
            "latency_sec": latency_sec,
            "stats": retrieval.stats or {},
            "contexts": compact_contexts,
            "nn_graph": nn_graph,
        }

    @app.post("/api/benchmark")
    def api_benchmark(req: BenchmarkRequest) -> dict[str, Any]:
        try:
            from src.evaluation.benchmark import run_benchmark

            retriever = state.get_benchmark_retriever()
            summary = run_benchmark(
                retriever=retriever,
                top_n=max(1, min(10, req.top_n)),
                hops=max(1, min(3, req.hops)),
            )
            return summary.model_dump() if hasattr(summary, "model_dump") else summary.dict()
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Benchmark failed: {exc}") from exc

    @app.post("/api/shutdown")
    def api_shutdown() -> dict[str, Any]:
        def _stop() -> None:
            time.sleep(0.25)
            _unload_ollama_models()
            state.release_heavy_models()
            gc.collect()
            os._exit(0)

        threading.Thread(target=_stop, daemon=True).start()
        return {"ok": True, "message": "Shutting down FaultLine Studio and releasing memory."}

    threading.Thread(target=state.ensure_loaded, daemon=True).start()

    return app


def run_studio(repo_path: str | Path = ".", host: str = "127.0.0.1", port: int = 8420, open_browser: bool = True) -> None:
    import webbrowser
    import uvicorn

    app = create_app(initial_repo=repo_path)
    url = f"http://{host}:{port}"
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    print(f"FaultLine Studio running at {url} (Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning")