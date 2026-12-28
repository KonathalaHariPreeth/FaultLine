# FaultLine — System Architecture

## 1. High-Level Pipeline

```text
  Local Repo / GitHub URL
            │
            ▼
  ┌──────────────────────────────────────────────────────────┐
  │ 1. Polyglot Parser (src/parser/)                         │
  │    • Python AST (ast_parser.py)                          │
  │    • Tree-sitter + regex + JS/TS/TSX alias resolver      │
  └──────────────────────────┬───────────────────────────────┘
                             ▼
  ┌──────────────────────────────────────────────────────────┐
  │ 2. Code Knowledge Graph (src/graph/knowledge_graph.py)   │
  │    • Directed NetworkX DiGraph (DEFINES / IMPORTS / CALLS)│
  └───────────────┬──────────────────────────┬───────────────┘
                  │                          │
                  ▼                          ▼
  ┌──────────────────────────────┐  ┌────────────────────────────────────┐
  │ 3A. Zero-LLM Graph Engine    │  │ 3B. Hybrid GraphRAG Retrieval      │
  │ • Risk triage (repo_scanner) │  │ • ChromaDB (bge-small-en-v1.5, CPU)│
  │ • Reverse-BFS blast radius   │  │ • N-hop NetworkX graph expansion   │
  │ • Context Dossier bundler    │  │ • Cross-Encoder rerank (CPU)       │
  └───────────────┬──────────────┘  └──────────────────┬─────────────────┘
                  │                                    │
                  └──────────────┬─────────────────────┘
                                 ▼
  ┌──────────────────────────────────────────────────────────┐
  │ 4. Local LLM & Verification Layer (src/llm/)             │
  │    • Ollama Chat & Streaming SSE Bug Auditor             │
  │    • Auto-Patcher (apply -> test -> auto-revert)         │
  │    • SARIF 2.1.0 & Markdown Exporters                    │
  └──────────────────────────────┬───────────────────────────┘
                                 ▼
      FaultLine Studio (FastAPI + Canvas) │ CLI │ MCP │ GitHub CI
```

---

## 2. Core Subsystems

### 2.1 Repository Ingestion & Polyglot Parsing (`src/parser/`)
* **`ast_parser.py`:** Parses Python modules via the standard `ast` module into `ParsedRepository` and `CodeNode` objects (`file`, `class`, `function`, `method`) capturing line spans, signatures, docstrings, imports, and call sites.
* **`polyglot_parser.py` (`parse_repository_universal`):** Walks non-Python source files while pruning ignored build/cache/venv directories (`SKIP_DIRS`) and binary/data files (`NON_INDEXABLE_EXTENSIONS`). Extracts symbols via Tree-sitter with regex fallbacks and provides a `_PolyglotEdge` fallback dataclass so non-Python repositories emit full dependency edges.
* **JS / TS / TSX Import & Symbol Resolution (`_augment_js_ts_edges`):**
  * Parses static `import`/`export ... from`, bare side-effect imports, and dynamic `import()` / `require()` calls.
  * Reads `tsconfig.json`, `tsconfig.app.json`, and `jsconfig.json` (`compilerOptions.baseUrl` and `paths`), plus `@/` and `~/` aliases, extensionless paths, and `index.*` barrel files.
  * Emits cross-file `IMPORTS` edges and imported-symbol `CALLS` edges.

### 2.2 Code Knowledge Graph (`src/graph/knowledge_graph.py`)
* **`CodeKnowledgeGraph.build_from_parsed_repo()`** constructs a directed `networkx.DiGraph` containing file, class, method, and function nodes connected by `DEFINES`, `IMPORTS`, and `CALLS` edges.
* **`_ingest_explicit_parsed_edges()`** resolves and attaches explicit polyglot edges onto the NetworkX graph using direct node-ID matching with normalized relative-path fallback.
* **`cli.py::load_repo_state()`** loads the repository through `CodeKnowledgeGraph` first and falls back to `_build_graph_fallback()` if needed.

### 2.3 Static Triage, Blast Radius & Context Bundler
* **Risk Triage (`src/llm/repo_scanner.py::rank_files_by_risk`):** Ranks source files in milliseconds using graph degree/centrality and static risk heuristics without calling an LLM.
* **Blast Radius (`src/retrieval/blast_radius.py::compute_blast_radius`):** Performs reverse BFS across incoming `CALLS` and `IMPORTS` edges up to `max_depth` hops to identify upstream callers and impacted files before code edits.
* **Context Bundler (`src/context_bundler.py`):** Compiles top-risk files or Git diffs together with blast-radius summaries and numbered source excerpts into a copy-ready GraphRAG Markdown dossier.

### 2.4 Hybrid GraphRAG Retrieval & Query Wave (`src/retrieval/`)
1. **Incremental Vector Index (`vector_store.py`):** Embeds code nodes into persistent ChromaDB collections using `BAAI/bge-small-en-v1.5` (CPU by default in `config.py`).
2. **Multi-Hop Graph Expansion (`hybrid_retriever.py`):** Seeds retrieval with top-K dense vector hits, expands neighbors across `N` hops in the NetworkX graph, and deduplicates overlapping container/child nodes.
3. **Graph-Aware Cross-Encoder Re-Ranking (`reranker.py`):** Scores candidate contexts against the query using `BAAI/bge-reranker-base` (CPU) to select the final Top-N code blocks.
4. **Query Wave Visualization (`studio_server.py` + `web/nn_canvas.js`):** Returns structured retrieval trace metadata (`query -> vector seeds -> graph hops -> top-N final context`) rendered as an animated 4-layer neural flow in Studio.

### 2.5 Local LLM Layer & Auto-Patcher (`src/llm/`)
* **`generator.py` (`LocalCodeLLM`):** Grounds local Ollama models (`qwen3.5:4b`, `gemma4:e2b`, etc.) with exact file paths, line ranges, and retrieved graph context.
* **`repo_scanner.py`:** Runs single-file, diff, or top-N audits with structured JSON finding extraction, per-file result caching, and Markdown / SARIF 2.1.0 report export.
* **`auto_patcher.py`:** Applies unified diff patches in isolation, executes the configured test command to verify the fix, and automatically reverts on failure.

### 2.6 Evaluation & Benchmarking (`src/evaluation/benchmark.py`)
* Compares **Standard Vector RAG** against **Hybrid GraphRAG** over synthetic multi-hop bug scenarios in `tests/sample_repo/` (`checkout_api` -> `billing_service` / `inventory_service` / `auth_service` -> utility modules).
* Reports **Recall@K**, **Root-Cause Hit Rate**, **MRR**, and **average retrieval latency**, accessible both programmatically and via Studio's **Benchmark** tab.

---

## 3. Studio API & Interface Surfaces

| Surface | Entry Point | Role |
| :--- | :--- | :--- |
| **FaultLine Studio** | `src/studio_server.py` + `web/` | Local FastAPI server & HTML5 Canvas UI on `http://127.0.0.1:8420`. |
| **Headless CLI** | `cli.py` (`faultline`) | Scriptable terminal workflows (`studio`, `triage`, `blast-radius`, `bundle`, `scan`, `pr-review`, `install-hook`, `setup`). |
| **MCP Server** | `mcp_server.py` | Exposes `triage_repo`, `blast_radius`, and `scan_repo` tools to MCP clients. |
| **GitHub Actions CI** | `.github/workflows/faultline-pr-review.yml` | Runs `src/pr_reviewer.py` on pull requests for blast-radius summaries and SARIF uploads. |
| **Streamlit UI (Optional)** | `app.py` + `src/ui/` | Alternative Streamlit frontend sharing the same parser, graph, and scanner core. |

### Key FaultLine Studio Endpoints (`src/studio_server.py`)

| Endpoint | Method | Purpose |
| :--- | :---: | :--- |
| `/api/status` | `GET` | Active repo path, node/edge/diff counts, git status, and available Ollama models. |
| `/api/repo/load` | `POST` | Switch local repo or shallow-clone a normalized public GitHub URL into `cloned_repos/`. |
| `/api/files` | `GET` | List files ranked by `smart` (Top Risk), `diff` (Git Diff), or `all`. |
| `/api/file` | `GET` | Read numbered file contents with path-traversal protection. |
| `/api/nn-graph` | `GET` | Serialize full repo graph or focused file Blast Radius for `web/nn_canvas.js`. |
| `/api/scan/stream` | `GET` | Server-Sent Events (SSE) live bug audit stream for `file`, `diff`, or `top5`. |
| `/api/bundle` | `POST` | Generate a zero-LLM GraphRAG Markdown dossier. |
| `/api/ask` | `POST` | Run Hybrid GraphRAG Q&A + return 4-layer Query Wave graph trace. |
| `/api/benchmark` | `POST` | Run Vector RAG vs. Hybrid GraphRAG benchmark on `tests/sample_repo/`. |
| `/api/shutdown` | `POST` | Release ML models, unload Ollama memory, and stop the Studio server cleanly. |

---

## 4. Resource, Reliability & Security Safeguards

* **Lazy ML Initialization:** Embedding (`SentenceTransformer`) and Cross-Encoder models initialize on CPU only when `/api/ask` or `/api/benchmark` is invoked, keeping Studio startup instantaneous and avoiding GPU VRAM contention with Ollama.
* **Explicit Device Resolution:** `config.py` defaults to CPU (`EMBEDDING_DEVICE = "cpu"`, `RERANKER_DEVICE = "cpu"`), and `_ensure_ml_models()` resolves `"auto"` safely to `"cuda"` or `"cpu"` so CPU-only PyTorch environments never crash.
* **Path Traversal Containment:** Both `src/studio_server.py` and `src/context_bundler.py` resolve requested paths and enforce containment within `repo_root` before reading from disk.
* **Fast-Fail Git Cloning:** Public GitHub URLs are stripped of `/tree/...` and query suffixes, cloned with `--depth 1` and `GIT_TERMINAL_PROMPT=0` into gitignored `cloned_repos/`, and failed/empty clone folders are removed automatically.