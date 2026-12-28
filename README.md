# FaultLine

**Local-First GraphRAG Code Intelligence, Blast-Radius Tracer & Bug Auditor**

FaultLine parses Python and polyglot codebases (TypeScript, TSX, JavaScript, Go, Java, C/C++, Rust, and more) into a directed **Code Knowledge Graph**, traces multi-hop upstream blast radius before you touch a line of code, and runs grounded local LLM audits, Q&A, and retrieval benchmarks via Ollama—with zero cloud telemetry.

---

## Key Features

### FaultLine Studio (`faultline studio .`)
A local FastAPI + HTML5 Canvas web interface (`http://127.0.0.1:8420`) built for fast codebase exploration and auditing:
* **Neural Graph & Blast Radius:** Interactive layered dependency graph (`web/nn_canvas.js`) with upstream impact spotlighting, pan/zoom/flow controls, double-click source inspection, and live public GitHub URL cloning into `cloned_repos/`.
* **Live SSE Auditor:** Streams local Ollama bug findings for a single **File**, **Git Diff**, or **Top 5** riskiest files with result caching, GraphRAG context injection, and one-click Markdown / SARIF 2.1.0 export.
* **Ask GraphRAG + Query Wave:** Runs Hybrid GraphRAG retrieval (ChromaDB vector search + NetworkX multi-hop expansion + Cross-Encoder re-ranking) with local Ollama synthesis, then animates the 4-layer **Query Wave** (`INPUT QUERY -> VECTOR SEEDS -> GRAPH HOPS -> TOP-N CONTEXT`) directly on the Neural Graph.
* **Benchmark Tab:** Evaluates Standard Vector RAG vs. Hybrid GraphRAG on the built-in multi-hop bug localization suite (`tests/sample_repo/`) with Recall@K, Root-Cause Hit Rate, MRR, and latency metrics.
* **Zero-LLM Context Dossier:** Copies a structured GraphRAG review bundle (files, call chains, and blast-radius risk) to your clipboard for any external reviewer or IDE agent.

### Polyglot Code Graph & Static Triage
* **Multi-Language Parsing:** Native Python AST parser (`src/parser/ast_parser.py`) paired with a universal Tree-sitter/regex parser (`src/parser/polyglot_parser.py`).
* **JS / TS / TSX Edge Resolution:** Resolves relative imports, `index.*` barrel files, `@/` and `~/` aliases, and `tsconfig.json` / `tsconfig.app.json` / `jsconfig.json` path mappings into cross-file `IMPORTS` and `CALLS` edges.
* **Instant Zero-LLM Risk Ranking:** Scores files in milliseconds using graph centrality and local heuristics before spending any LLM compute.

### Headless CLI, Git Hooks, CI & MCP
* **CLI (`faultline`):** Scriptable commands for Studio, static triage, blast-radius checks, diff audits, context bundling, automated PR reviews, patch verification/revert, and pre-commit hooks.
* **CI / PR Review:** Includes `.github/workflows/faultline-pr-review.yml` for automated PR blast-radius comments and SARIF 2.1.0 security uploads.
* **MCP Server (`mcp_server.py`):** Exposes `triage_repo`, `blast_radius`, and `scan_repo` tools to MCP-compatible AI coding agents.

---

## Project Structure

```text
FaultLine/
├── cli.py                        # FaultLine CLI entry point (`faultline`)
├── mcp_server.py                 # Model Context Protocol (MCP) server
├── app.py                        # Optional Streamlit web interface
├── config.py                     # Model, CPU device, and retrieval defaults
├── pyproject.toml                # Package metadata & `faultline` CLI entry point
├── requirements.txt              # Python dependencies
├── .github/workflows/
│   └── faultline-pr-review.yml   # Automated PR review & SARIF upload workflow
├── src/
│   ├── studio_server.py          # FastAPI backend (graph, SSE audit, /api/ask, /api/benchmark)
│   ├── context_bundler.py        # Zero-LLM GraphRAG dossier builder
│   ├── pr_reviewer.py            # PR diff blast-radius & SARIF/Markdown reviewer
│   ├── git_hook.py               # Pre-commit hook installer/uninstaller
│   ├── platform_adapters.py      # Native editor/agent adapter setup
│   ├── parser/
│   │   ├── ast_parser.py         # Python AST parser & universal entry point
│   │   └── polyglot_parser.py    # Universal Tree-sitter/regex + JS/TS/TSX edge resolver
│   ├── graph/
│   │   └── knowledge_graph.py    # NetworkX CodeKnowledgeGraph builder
│   ├── retrieval/
│   │   ├── blast_radius.py       # Reverse-BFS upstream caller impact analyzer
│   │   ├── vector_store.py       # Persistent ChromaDB incremental code index
│   │   ├── reranker.py           # Local Cross-Encoder re-ranker (bge-reranker-base)
│   │   └── hybrid_retriever.py   # Vector + N-hop Graph + Cross-Encoder pipeline
│   ├── llm/
│   │   ├── generator.py          # Local Ollama chat wrapper
│   │   ├── repo_scanner.py       # Heuristic risk ranking & LLM bug scanner
│   │   └── auto_patcher.py       # Patch apply, test verification & auto-revert
│   ├── evaluation/
│   │   └── benchmark.py          # Vector RAG vs. Hybrid GraphRAG benchmark runner
│   └── ui/                       # Optional Streamlit UI modules
├── web/
│   ├── index.html                # FaultLine Studio shell
│   ├── app.js                    # Studio state, SSE auditor, Ask & Benchmark UI
│   ├── nn_canvas.js              # Interactive Neural Graph & Query Wave canvas
│   └── styles.css                # Studio styling & layout
└── tests/
    ├── test_faultline_core.py    # Core CLI, parser, bundler, PR review & Studio API tests
    └── sample_repo/              # Synthetic multi-hop bug localization test suite
```

---

## Quick Run

```bash
# Launch FaultLine Studio on the current repository
faultline studio .

# Instant zero-LLM risk triage
faultline triage .

# Trace upstream callers before editing a file
faultline blast-radius . src/context_bundler.py

# Audit uncommitted Git changes and export SARIF 2.1.0
faultline scan . --diff --sarif report.sarif
```

* Full installation and every command to run: **[QUICKSTART.md](QUICKSTART.md)**
* Internal pipeline, APIs, and design details: **[ARCHITECTURE.md](ARCHITECTURE.md)**
* Release history: **[CHANGELOG.md](CHANGELOG.md)**