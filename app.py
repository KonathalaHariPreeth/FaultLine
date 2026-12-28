from __future__ import annotations
from src.ui.nn_graph import render_nn_graph
from src.ui.repo_scan_tab import render_full_repo_scan_tab

import os
import re
import subprocess
import zipfile
import sys
import time
from pathlib import Path
from typing import Any

# Silence Windows HuggingFace symlink notice before model imports
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import networkx as nx
import pandas as pd
import streamlit as st
import streamlit.components.v1 as components
from pyvis.network import Network
from sentence_transformers import CrossEncoder, SentenceTransformer

from config import (
    DATA_DIR,
    EMBEDDING_DEVICE,
    EMBEDDING_MODEL_NAME,
    GRAPH_HOPS,
    GRAPHS_DIR,
    MAX_GRAPH_CANDIDATES,
    OLLAMA_MODEL_NAME,
    PROJECT_ROOT,
    RERANK_TOP_N,
    RERANKER_DEVICE,
    RERANKER_MODEL_NAME,
    SAMPLE_REPO_DIR,
    VECTOR_TOP_K,
)
from src.evaluation.benchmark import (
    BENCHMARK_CASES,
    ensure_sample_repo,
    run_benchmark,
)
from src.graph.knowledge_graph import CodeKnowledgeGraph
from src.llm.generator import LocalCodeLLM, list_local_models
from src.parser.ast_parser import parse_repository
from src.retrieval.hybrid_retriever import HybridCodeRetriever, RetrievalResult
from src.retrieval.reranker import CodeReranker
from src.retrieval.vector_store import CodeVectorStore, make_collection_name

CLONED_REPOS_DIR = DATA_DIR / "cloned_repos"
CLONED_REPOS_DIR.mkdir(parents=True, exist_ok=True)
UPLOADED_REPOS_DIR = DATA_DIR / "uploaded_repos"
UPLOADED_REPOS_DIR.mkdir(parents=True, exist_ok=True)


# ==============================================================================
# Cached ML Models (Loaded Once Per Session on CPU)
# ==============================================================================
@st.cache_resource(show_spinner="Loading BAAI/bge-small-en-v1.5 embedding model on CPU...")
def load_embedder() -> SentenceTransformer:
    return SentenceTransformer(EMBEDDING_MODEL_NAME, device=EMBEDDING_DEVICE)


@st.cache_data(ttl=60, show_spinner=False)
def get_cached_local_models() -> list[str]:
    return list_local_models()

@st.cache_resource(show_spinner="Loading BAAI/bge-reranker-base Cross-Encoder on CPU...")
def load_reranker() -> CodeReranker:
    model = CrossEncoder(RERANKER_MODEL_NAME, device=RERANKER_DEVICE, max_length=256)
    return CodeReranker(model=model)


# ==============================================================================
# Repository Resolution & Indexing Helpers
# ==============================================================================
def resolve_repo_input(repo_input: str) -> Path:
    """Accept either a local directory path or a public GitHub HTTPS URL."""
    cleaned = repo_input.strip()
    if cleaned.startswith(("http://", "https://")):
        parts = [seg for seg in cleaned.rstrip("/").removesuffix(".git").split("/") if seg]
        raw_slug = "_".join(parts[-2:]) if len(parts) >= 2 else (parts[-1] if parts else "")
        repo_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_slug).strip(".") or "cloned_repo"
        dest = CLONED_REPOS_DIR / repo_name
        if not dest.exists():
            result = subprocess.run(
                ["git", "clone", "--depth", "1", cleaned, str(dest)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                raise RuntimeError(f"git clone failed:\n{result.stderr.strip()}")
        return dest.resolve()

    path = Path(cleaned).expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"Local folder not found: {path}")
    return path


def index_repository(repo_path: Path) -> dict[str, Any]:
    """Parse Python AST, build NetworkX graph, save JSON, and index ChromaDB."""
    t0 = time.perf_counter()
    parsed = parse_repository(repo_path)

    kg = CodeKnowledgeGraph()
    kg.build_from_parsed_repo(parsed)

    col_name = make_collection_name(parsed.repo_path)
    graph_file = GRAPHS_DIR / f"{col_name}.json"
    kg.save(graph_file)

    embedder = load_embedder()
    reranker = load_reranker()
    vector_store = CodeVectorStore(collection_name=col_name, embedder=embedder)
    indexed_count = vector_store.index_parsed_repo(parsed, reset=False)
    retriever = HybridCodeRetriever(
        vector_store=vector_store,
        knowledge_graph=kg,
        reranker=reranker,
    )

    elapsed = round(time.perf_counter() - t0, 2)
    return {
        "repo_path": str(repo_path),
        "collection_name": col_name,
        "graph_file": str(graph_file),
        "kg": kg,
        "vector_store": vector_store,
        "retriever": retriever,
        "indexed_vectors": indexed_count,
        "skipped_files": parsed.skipped_files,
        "summary": kg.summary(),
        "index_time_sec": elapsed,
    }


# ==============================================================================
# Interactive PyVis Dependency Graph Renderer
# ==============================================================================
NODE_TYPE_COLORS = {
    "file": "#64748b",      # Slate
    "class": "#a855f7",     # Purple
    "function": "#3b82f6",  # Blue
    "method": "#14b8a6",    # Teal
}

EDGE_COLORS = {
    "CALLS": "#f97316",     # Orange
    "IMPORTS": "#38bdf8",   # Sky
    "DEFINES": "#475569",   # Muted gray
}


def render_pyvis_graph(
    subgraph: nx.DiGraph,
    seed_ids: set[str] | None = None,
    top_ids: set[str] | None = None,
    height_px: int = 480,
) -> None:
    """Render a NetworkX DiGraph interactively inside Streamlit via PyVis."""
    if subgraph.number_of_nodes() == 0:
        st.info("No nodes to display for the current filter.")
        return

    seed_ids = seed_ids or set()
    top_ids = top_ids or set()

    net = Network(
        height=f"{height_px}px",
        width="100%",
        directed=True,
        bgcolor="#0e1117",
        cdn_resources="in_line",
    )
    net.barnes_hut(
        gravity=-3200,
        central_gravity=0.35,
        spring_length=130,
        spring_strength=0.04,
    )

    for nid, attrs in subgraph.nodes(data=True):
        ntype = attrs.get("node_type", "unknown")
        name = attrs.get("name", nid)
        fpath = attrs.get("file_path", "")
        lines = f"L{attrs.get('start_line', 1)}-L{attrs.get('end_line', 1)}"
        sig = attrs.get("signature", "")
        doc = (attrs.get("docstring") or "").strip().splitlines()[0] if attrs.get("docstring") else ""

        # Highlight retrieval roles when viewing a query subgraph
        if nid in top_ids and nid not in seed_ids:
            color = "#22c55e"  # Emerald: graph-discovered node promoted into Top-N
            size = 24
            role_tag = "Top-N (Graph-Discovered)"
        elif nid in seed_ids:
            color = "#f59e0b"  # Amber: initial vector seed
            size = 24
            role_tag = "Vector Seed (Hop 0)"
        else:
            color = NODE_TYPE_COLORS.get(ntype, "#94a3b8")
            size = 18 if ntype in ("class", "file") else 15
            role_tag = ntype.title()

        tooltip = f"{nid}\nRole: {role_tag}\nType: {ntype} ({lines})\nFile: {fpath}"
        if sig:
            tooltip += f"\nSignature: {sig}"
        if doc:
            tooltip += f"\nDoc: {doc[:120]}"

        net.add_node(
            nid,
            label=name,
            title=tooltip,
            color=color,
            size=size,
            shape="box" if ntype == "file" else ("diamond" if ntype == "class" else "dot"),
        )

    for u, v, attrs in subgraph.edges(data=True):
        rel = attrs.get("relation", "RELATED")
        net.add_edge(
            u,
            v,
            label=rel,
            title=rel,
            color=EDGE_COLORS.get(rel, "#94a3b8"),
            dashes=(rel == "IMPORTS"),
            arrows="to",
            font={"size": 10, "color": "#cbd5e1", "strokeWidth": 0},
        )

    html_str = net.generate_html()
    st.iframe(html_str, height=height_px + 20)


def render_context_cards(result: RetrievalResult) -> None:
    """Display retrieved code contexts with hop badges, scores, and syntax-highlighted code."""
    if not result.contexts:
        st.warning("No contexts retrieved.")
        return

    for rank, ctx in enumerate(result.contexts, start=1):
        hop = ctx.get("hop", 0)
        via = ctx.get("via_relation", "SEED")
        vec = ctx.get("vector_score")
        rerank = ctx.get("rerank_score")

        score_parts: list[str] = []
        if rerank is not None:
            logit = ctx.get("rerank_logit")
            if rerank < 0.001 and logit is not None:
                score_parts.append(f"Rerank: {rerank:.3f} (logit {logit:.2f})")
            else:
                score_parts.append(f"Rerank: {rerank:.3f}")
        if vec is not None:
            score_parts.append(f"Vector: {vec:.3f}")
        score_parts.append(f"Hop {hop} ({via})")

        title = f"#{rank} `{ctx['node_id']}` — " + " | ".join(score_parts)
        with st.expander(title, expanded=(rank == 1)):
            st.caption(
                f"File: `{ctx.get('file_path')}` "
                f"(L{ctx.get('start_line', 1)}–L{ctx.get('end_line', 1)}) | "
                f"Type: `{ctx.get('node_type')}`"
            )
            if ctx.get("via_source"):
                st.caption(f"Graph Path: linked via `{via}` from `{ctx['via_source']}`")
            code = (ctx.get("source_code") or ctx.get("document") or "").strip()
            st.code(code, language="python")


# ==============================================================================
# Page Configuration & Sidebar Controls
# ==============================================================================
st.set_page_config(
    page_title="Codebase GraphRAG & Bug-Localization Engine",
    page_icon="🕸️",
    layout="wide",
)


st.markdown(
    """<style>
    [data-stale="true"], .stElementContainer[data-stale="true"] {
        opacity: 1 !important;
        transition: none !important;
    }
    </style>""",
    unsafe_allow_html=True,
)

st.title("🕸️ Local Codebase GraphRAG & Bug-Localization Engine")
st.caption(
    "100% Free & Local | Python AST · NetworkX Knowledge Graph · "
    "ChromaDB (bge-small-en-v1.5) · Cross-Encoder (bge-reranker-base) · Ollama"
)

# Make sure the synthetic demo repo exists so one-click loading works immediately
if not st.session_state.get("sample_repo_ready"):
    ensure_sample_repo(SAMPLE_REPO_DIR, overwrite=False)
    st.session_state["sample_repo_ready"] = True


def pick_folder_dialog() -> str:
    script = (
        "import ctypes, tkinter as tk; from tkinter import filedialog; "
        "\ntry:\n ctypes.windll.shcore.SetProcessDpiAwareness(2)\n"
        "except Exception:\n"
        " try:\n  ctypes.windll.user32.SetProcessDPIAware()\n"
        " except Exception:\n  pass\n"
        "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True); "
        "path = filedialog.askdirectory(title='Select Repository Folder'); "
        "root.destroy(); print(path or '')"
    )
    res = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode == 0 and res.stdout.strip():
        return res.stdout.strip()
    ps_script = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.SelectedPath }"
    )
    ps_res = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        check=False,
    )
    return ps_res.stdout.strip()


def save_uploaded_files(uploaded_files: list[Any]) -> Path:
    batch_dir = UPLOADED_REPOS_DIR / f"upload_{int(time.time())}"
    batch_dir.mkdir(parents=True, exist_ok=True)
    for uf in uploaded_files:
        name = Path(uf.name).name
        if name.lower().endswith(".zip"):
            zip_path = batch_dir / name
            zip_path.write_bytes(uf.getvalue())
            extract_root = batch_dir / zip_path.stem
            extract_root.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(zip_path, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    rel = Path(member.filename)
                    if rel.is_absolute() or ".." in rel.parts:
                        continue
                    target = extract_root / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(zf.read(member))
            zip_path.unlink(missing_ok=True)
        else:
            (batch_dir / name).write_bytes(uf.getvalue())
    return batch_dir.resolve()


def _on_preset_change() -> None:
    p = st.session_state["preset_choice"]
    if p == "Sample Buggy Repo (tests/sample_repo)":
        st.session_state["repo_input_box"] = str(SAMPLE_REPO_DIR)
    elif p == "This Project (D:\\FaultLine)":
        st.session_state["repo_input_box"] = str(PROJECT_ROOT)
    else:
        st.session_state["repo_input_box"] = ""


def _on_browse_folder() -> None:
    chosen = pick_folder_dialog()
    if chosen:
        st.session_state["repo_input_box"] = chosen
        st.session_state["preset_choice"] = "Custom Local Path / GitHub URL"

with st.sidebar:
    st.header("1. Repository Setup")
    source_mode = st.radio(
        "Input Method",
        options=["Folder / GitHub URL", "Drag & Drop (Any File / .zip)"],
        horizontal=True,
    )

    uploaded_files = None
    repo_input = ""

    if source_mode == "Folder / GitHub URL":
        st.session_state.setdefault("preset_choice", "Sample Buggy Repo (tests/sample_repo)")
        st.session_state.setdefault("repo_input_box", str(SAMPLE_REPO_DIR))

        st.selectbox(
            "Quick Presets",
            options=[
                "Sample Buggy Repo (tests/sample_repo)",
                "This Project (D:\\FaultLine)",
                "Custom Local Path / GitHub URL",
            ],
            key="preset_choice",
            on_change=_on_preset_change,
        )

        st.button(
            "Browse Folder (File Explorer)",
            on_click=_on_browse_folder,
            use_container_width=True,
        )

        repo_input = st.text_input(
            "Local Repo Path or GitHub URL",
            key="repo_input_box",
            placeholder=r"D:\my_repo or https://github.com/user/repo",
        )
    else:
        uploaded_files = st.file_uploader(
            "Drag & drop  files or a zipped project folder",
            type=None,
            accept_multiple_files=True,
        )

    if st.button("Parse & Index Repository", type="primary", use_container_width=True):
        try:
            if source_mode == "Drag & Drop (Any File / .zip)":
                if not uploaded_files:
                    st.error("Please drag and drop at least one code file or .zip archive.")
                else:
                    with st.spinner("Extracting files, building Knowledge Graph & ChromaDB index..."):
                        resolved_path = save_uploaded_files(uploaded_files)
                        st.session_state["repo_state"] = index_repository(resolved_path)
                        st.session_state.pop("benchmark_summary", None)
                    st.success(f"Indexed in {st.session_state['repo_state']['index_time_sec']}s!")
            else:
                if not repo_input.strip():
                    st.error("Please select a folder, enter a path, or paste a GitHub URL.")
                else:
                    with st.spinner("Cloning/parsing AST, building Knowledge Graph & ChromaDB index..."):
                        resolved_path = resolve_repo_input(repo_input)
                        st.session_state["repo_state"] = index_repository(resolved_path)
                        st.session_state.pop("benchmark_summary", None)
                    st.success(f"Indexed in {st.session_state['repo_state']['index_time_sec']}s!")
        except Exception as exc:
            st.error(f"Indexing failed: {exc}")

    st.divider()
    st.header("2. Retrieval & LLM Settings")

    local_models = get_cached_local_models()
    if not local_models:
        local_models = [OLLAMA_MODEL_NAME]
    default_idx = (
        local_models.index(OLLAMA_MODEL_NAME)
        if OLLAMA_MODEL_NAME in local_models
        else 0
    )
    selected_model = st.selectbox("Local Ollama Model", options=local_models, index=default_idx)
    think_mode = st.toggle(
        "Enable Thinking Mode",
        value=False,
        help="Slower, but lets reasoning models trace multi-step bugs internally before answering.",
    )
    use_llm = st.toggle(
        "Generate LLM Answer",
        value=True,
        help="Turn off to inspect retrieval & subgraph results instantly without waiting on Ollama.",
    )

    with st.expander("Advanced GraphRAG Hyperparameters", expanded=False):
        vector_top_k = st.slider("Initial Vector Seeds (Top-K)", 2, 12, VECTOR_TOP_K)
        graph_hops = st.slider("NetworkX Traversal Hops", 1, 2, 2)
        max_candidates = st.slider("Max Graph Candidates", 10, 40, max(MAX_GRAPH_CANDIDATES, 25))
        top_n = st.slider("Final Re-Ranked Contexts (Top-N)", 3, 8, RERANK_TOP_N)

    if "repo_state" in st.session_state:
        st.divider()
        s = st.session_state["repo_state"]["summary"]
        st.markdown("**Active Index**")
        st.caption(f"`{st.session_state['repo_state']['repo_path']}`")
        c1, c2 = st.columns(2)
        c1.metric("Nodes", s["total_nodes"])
        c2.metric("Edges", s["total_edges"])
        st.caption(f"Edges: {s['edges_by_relation']}")


# ==============================================================================
# Main Workspace Tabs
# ==============================================================================
tab_qa, tab_graph, tab_bench, tab_full_scan = st.tabs([
        "🔍 Bug Localization & Q&A",
        "🗺️ Dependency Graph Explorer",
        "📊 Vector RAG vs. GraphRAG Benchmark",
    "🛡️ Full Repo Bug Scan",
])

# ------------------------------------------------------------------------------
# TAB 1: Bug Localization & Q&A
# ------------------------------------------------------------------------------
with tab_qa:
    if "repo_state" not in st.session_state:
        st.info(
            "Select a repository in the left sidebar and click **Parse & Index Repository** to begin."
        )
    else:
        state = st.session_state["repo_state"]
        retriever: HybridCodeRetriever = state["retriever"]
        kg: CodeKnowledgeGraph = state["kg"]

        # Show clickable bug-report presets when the sample repo is loaded
        if Path(state["repo_path"]).resolve() == SAMPLE_REPO_DIR.resolve():
            st.markdown("**Try a Sample Multi-Hop Bug Report:**")
            btn_cols = st.columns(len(BENCHMARK_CASES))
            for col, bcase in zip(btn_cols, BENCHMARK_CASES):
                if col.button(f"{bcase.case_id}", help=bcase.title, use_container_width=True):
                    st.session_state["qa_query"] = bcase.query

        query = st.text_area(
            "Ask an architectural question or describe a bug symptom:",
            key="qa_query",
            height=90,
            placeholder=(
                "e.g., Customers applying a percentage promo code at checkout only receive "
                "one-tenth of the expected discount. Where is the bug?"
            ),
        )

        col_mode, col_run = st.columns([2, 1])
        run_mode = col_mode.radio(
            "Retrieval Strategy",
            options=["Hybrid GraphRAG", "Standard Vector RAG", "Compare Both (Side-by-Side)"],
            horizontal=True,
        )
        run_clicked = col_run.button("🚀 Analyze Codebase", type="primary", use_container_width=True)

        if run_clicked and query.strip():
            if run_mode == "Compare Both (Side-by-Side)":
                with st.spinner("Running Standard Vector RAG and Hybrid GraphRAG..."):
                    t0 = time.perf_counter()
                    vec_res = retriever.retrieve(query, mode="vector", top_n=top_n)
                    vec_ms = round((time.perf_counter() - t0) * 1000, 1)

                    t1 = time.perf_counter()
                    gr_res = retriever.retrieve(
                        query,
                        mode="graphrag",
                        vector_top_k=vector_top_k,
                        hops=graph_hops,
                        max_candidates=max_candidates,
                        top_n=top_n,
                    )
                    gr_ms = round((time.perf_counter() - t1) * 1000, 1)

                left, right = st.columns(2)
                with left:
                    st.subheader(f"Standard Vector RAG ({vec_ms} ms)")
                    render_context_cards(vec_res)
                with right:
                    st.subheader(
                        f"Hybrid GraphRAG ({gr_ms} ms | "
                        f"+{gr_res.stats['graph_discovered_in_top_n']} graph-discovered)"
                    )
                    render_context_cards(gr_res)

                st.subheader("Retrieved Dependency Subgraph (Hybrid GraphRAG)")
                st.caption("🟡 Amber = Vector Seed (Hop 0) | 🟢 Emerald = Graph-Discovered in Top-N | 🟠 Orange edge = CALLS")
                sub_nodes = list(dict.fromkeys(gr_res.seed_ids + [c["node_id"] for c in gr_res.contexts]))
                render_nn_graph(
                    kg.get_subgraph(sub_nodes),
                    seed_ids=set(gr_res.seed_ids),
                    top_ids=[c["node_id"] for c in gr_res.contexts],
                    query_label=query[:80],
                    context_scores={c["node_id"]: c for c in gr_res.contexts},
                    height_px=470,
                )

                if use_llm:
                    st.subheader(f"LLM Diagnosis ({selected_model} using Hybrid GraphRAG Contexts)")
                    llm = LocalCodeLLM(model_name=selected_model)
                    try:
                        t_llm = time.perf_counter()
                        st.write_stream(llm.generate_stream(query, gr_res, think=think_mode))
                        st.caption(f"Completed in {time.perf_counter() - t_llm:.2f}s on `{selected_model}`")
                    except Exception as exc:
                        st.error(f"Ollama generation failed: {exc}")

            else:
                mode_key = "graphrag" if run_mode == "Hybrid GraphRAG" else "vector"
                with st.spinner(f"Retrieving code contexts via {run_mode}..."):
                    t0 = time.perf_counter()
                    res = retriever.retrieve(
                        query,
                        mode=mode_key,
                        vector_top_k=vector_top_k,
                        hops=graph_hops,
                        max_candidates=max_candidates,
                        top_n=top_n,
                    )
                    ret_ms = round((time.perf_counter() - t0) * 1000, 1)

                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Vector Seeds", res.stats.get("vector_seeds", 0))
                m2.metric("Graph Candidates", res.stats.get("graph_candidates", 0))
                m3.metric("Graph-Discovered in Top-N", res.stats.get("graph_discovered_in_top_n", 0))
                m4.metric("Retrieval Latency", f"{ret_ms} ms")

                if use_llm:
                    st.subheader(f"🤖 Local LLM Diagnosis (`{selected_model}`)")
                    llm = LocalCodeLLM(model_name=selected_model)
                    try:
                        t_llm = time.perf_counter()
                        st.write_stream(llm.generate_stream(query, res, think=think_mode))
                        st.caption(f"Generated in {time.perf_counter() - t_llm:.2f}s using `{selected_model}`")
                    except Exception as exc:
                        st.error(f"Ollama generation failed: {exc}")

                st.divider()
                c_left, c_right = st.columns([1.15, 1])
                with c_left:
                    st.subheader(f"Top-{top_n} Retrieved Code Contexts")
                    render_context_cards(res)
                with c_right:
                    st.subheader("Retrieved Dependency Subgraph")
                    st.caption("🟡 Amber = Vector Seed | 🟢 Emerald = Graph-Discovered | 🟠 CALLS | 🔵 IMPORTS")
                    sub_nodes = list(dict.fromkeys(res.seed_ids + [c["node_id"] for c in res.contexts]))
                    render_nn_graph(
                        kg.get_subgraph(sub_nodes),
                        seed_ids=set(res.seed_ids),
                        top_ids=[c["node_id"] for c in res.contexts],
                        query_label=query[:80],
                        context_scores={c["node_id"]: c for c in res.contexts},
                        height_px=480,
                    )

# ------------------------------------------------------------------------------
# TAB 2: Full Repository Dependency Graph Explorer
# ------------------------------------------------------------------------------
with tab_graph:
    if "repo_state" not in st.session_state:
        st.info("Index a repository from the sidebar to explore its Knowledge Graph.")
    else:
        kg: CodeKnowledgeGraph = st.session_state["repo_state"]["kg"]
        all_files = sorted(
            {
                attrs.get("file_path", "")
                for _, attrs in kg.graph.nodes(data=True)
                if attrs.get("file_path")
            }
        )

        f1, f2, f3 = st.columns([1.5, 1.5, 1])
        selected_files = f1.multiselect(
            "Filter by File (empty = all files)",
            options=all_files,
            default=[],
        )
        selected_types = f2.multiselect(
            "Include Node Types",
            options=["file", "class", "function", "method"],
            default=["class", "function", "method"],
        )
        selected_rels = f3.multiselect(
            "Edge Relations",
            options=["CALLS", "IMPORTS", "DEFINES"],
            default=["CALLS", "IMPORTS", "DEFINES"],
        )

        filtered_nodes = [
            nid
            for nid, attrs in kg.graph.nodes(data=True)
            if attrs.get("node_type") in selected_types
            and (not selected_files or attrs.get("file_path") in selected_files)
        ]

        # Cap huge repos so browser physics stays responsive
        if len(filtered_nodes) > 120:
            st.warning(
                f"Showing first 120 of {len(filtered_nodes)} nodes for smooth browser rendering. "
                "Filter by specific files above to inspect deeper."
            )
            filtered_nodes = filtered_nodes[:120]

        sub = kg.get_subgraph(filtered_nodes)
        edges_to_drop = [
            (u, v)
            for u, v, d in sub.edges(data=True)
            if d.get("relation") not in selected_rels
        ]
        sub.remove_edges_from(edges_to_drop)

        st.caption(
            f"Displaying **{sub.number_of_nodes()}** nodes and **{sub.number_of_edges()}** edges. "
            "Drag nodes to rearrange; hover for signatures and line numbers."
        )
        render_nn_graph(sub, height_px=580)

# ------------------------------------------------------------------------------
# TAB 3: Automated Vector RAG vs. GraphRAG Benchmark
# ------------------------------------------------------------------------------
with tab_bench:
    st.subheader("Multi-Hop Bug-Localization Benchmark (`tests/sample_repo`)")
    st.markdown(
        "Evaluates **5 cross-file bug scenarios** where the bug report describes the user-facing "
        "symptom in `services/` while the actual root cause lives 1 hop away in a `utils/` helper."
    )

    if st.button("▶️ Run Vector RAG vs. GraphRAG Benchmark", type="primary"):
        with st.spinner("Indexing sample_repo and running 5-case comparative benchmark..."):
            sample_dir = ensure_sample_repo(SAMPLE_REPO_DIR, overwrite=False)
            parsed = parse_repository(sample_dir)
            kg_bench = CodeKnowledgeGraph()
            kg_bench.build_from_parsed_repo(parsed)
            store_bench = CodeVectorStore(
                collection_name=make_collection_name(sample_dir),
                embedder=load_embedder(),
            )
            store_bench.index_parsed_repo(parsed, reset=False)
            bench_retriever = HybridCodeRetriever(
                vector_store=store_bench,
                knowledge_graph=kg_bench,
                reranker=load_reranker(),
            )
            st.session_state["benchmark_summary"] = run_benchmark(
                bench_retriever,
                vector_top_k=vector_top_k,
                hops=graph_hops,
                max_candidates=max_candidates,
                top_n=top_n,
            )

    if "benchmark_summary" in st.session_state:
        bs = st.session_state["benchmark_summary"]

        k1, k2, k3, k4 = st.columns(4)
        k1.metric(
            f"Root-Cause Hit@{bs.top_n} (GraphRAG)",
            f"{bs.graphrag_root_hit_rate * 100:.1f}%",
            delta=f"{(bs.graphrag_root_hit_rate - bs.vector_root_hit_rate) * 100:+.1f}% vs Vector",
        )
        k2.metric(
            f"Mean Recall@{bs.top_n} (GraphRAG)",
            f"{bs.graphrag_avg_recall * 100:.1f}%",
            delta=f"{(bs.graphrag_avg_recall - bs.vector_avg_recall) * 100:+.1f}% vs Vector",
        )
        k3.metric(
            f"Root-Cause MRR@{bs.top_n} (GraphRAG)",
            f"{bs.graphrag_avg_mrr:.3f}",
            delta=f"{bs.graphrag_avg_mrr - bs.vector_avg_mrr:+.3f} vs Vector",
        )
        k4.metric(
            "Avg Retrieval Latency",
            f"{bs.graphrag_avg_latency_ms:.0f} ms",
            delta=f"Vector: {bs.vector_avg_latency_ms:.0f} ms",
            delta_color="off",
        )

        # Native Streamlit bar chart comparing the two architectures
        chart_df = pd.DataFrame(
            {
                "Metric": [
                    f"Root-Cause Hit@{bs.top_n} (%)",
                    f"Mean Recall@{bs.top_n} (%)",
                    f"MRR@{bs.top_n} (x100)",
                ],
                "Standard Vector RAG": [
                    bs.vector_root_hit_rate * 100,
                    bs.vector_avg_recall * 100,
                    bs.vector_avg_mrr * 100,
                ],
                "Hybrid GraphRAG": [
                    bs.graphrag_root_hit_rate * 100,
                    bs.graphrag_avg_recall * 100,
                    bs.graphrag_avg_mrr * 100,
                ],
            }
        ).set_index("Metric")
        st.bar_chart(chart_df)

        # Detailed per-case table
        rows = []
        for c in bs.cases:
            rows.append(
                {
                    "Case": c.case_id,
                    "Bug Scenario": c.title,
                    "Root Cause Helper": c.root_cause_id,
                    "Vector Root Rank": f"#{c.vector_root_rank}" if c.vector_root_rank else "MISS",
                    "GraphRAG Root Rank": f"#{c.graphrag_root_rank}" if c.graphrag_root_rank else "MISS",
                    "Vector Recall": c.vector_recall,
                    "GraphRAG Recall": c.graphrag_recall,
                    "GraphRAG Latency (ms)": c.graphrag_latency_ms,
                }
            )
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

with tab_full_scan:
    render_full_repo_scan_tab(st.session_state.get("repo_state"))
