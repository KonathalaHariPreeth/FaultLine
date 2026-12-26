# ⚡ FaultLine — Local Codebase GraphRAG & Bug-Localization Engine

A **100% free, local-first** multi-language codebase intelligence and bug-localization engine. Instead of relying on vector similarity alone, it combines **AST + Polyglot parsing**, a **NetworkX Knowledge Graph**, **ChromaDB semantic search**, a **Cross-Encoder re-ranker**, and **local Ollama LLMs** to trace cross-file bugs and visualize execution flows.

---

## ✨ Key Features

- **Multi-Language Parsing (`src/parser/`)**
  - Uses Python's native `ast` module for exact Python call graphs and `polyglot_parser.py` (with automatic `tree-sitter-language-pack` AST support + structural fallback) for JS/TS, Java, C/C++, C#, Go, Rust, SQL, HTML, CSS, and more.
  - Extracts `file`, `class`, `function`, and `method` nodes along with `DEFINES`, `IMPORTS`, and `CALLS` edges.
- **Hybrid GraphRAG Retrieval**
  - Seeds semantic matches via **ChromaDB** (`BAAI/bge-small-en-v1.5`), expands 1–2 hop structural dependencies in **NetworkX**, and re-ranks candidates with a **Cross-Encoder** (`BAAI/bge-reranker-base`).
  - Supports **Hybrid GraphRAG**, **Standard Vector RAG**, and **Side-by-Side Comparison** modes.
- **Interactive Circular Neural Graph UI (`src/ui/nn_graph.py`)**
  - Custom 60 FPS HTML5 Canvas graph with dark circular nodes, forward-pass signal pulses, category-grouped columns (`FILES`, `ENTRYPOINTS & CLASSES`, `CORE METHODS`, `HELPERS`), Flow/Radial layouts, drag/pan/zoom, and click-to-spotlight.
- **Graph-Aware Full Repo Bug Scan (`src/llm/repo_scanner.py`, `src/ui/repo_scan_tab.py`)**
  - **Smart Fast Scan:** Runs millisecond local static + graph risk triage to prioritize bug-prone files and skip docs/configs.
  - **1-Hop Cross-File Context:** Attaches called functions from other files so the LLM catches cross-file contract/unit mismatches.
  - **SHA-256 Chunk Cache:** Stores chunk results in `ai_cache/scan_cache.json` for instant repeat scans.
  - **Live Bug Feed & Export:** Streams findings as each chunk completes and exports reports to Markdown (`.md`).
- **Flexible Repository Input**
  - Load any local folder (DPI-aware native folder picker), paste a GitHub URL, or drag-and-drop source files / `.zip` archives.

---

## 🏗️ Project Structure

> Deep dive into the data flow, graph schema, and 4 GB VRAM optimizations in **[🏗️ ARCHITECTURE.md](ARCHITECTURE.md)**.

```text
FaultLine/
├── app.py                        # Streamlit entry point & 4-tab UI
├── src/
│   ├── parser/
│   │   ├── ast_parser.py         # Python AST parser + universal hook
│   │   └── polyglot_parser.py    # Multi-language Tree-sitter & structural parser
│   ├── retrieval/                # NetworkX graph, ChromaDB store & Cross-Encoder reranker
│   ├── llm/
│   │   ├── generator.py          # Local Ollama streaming & diagnosis engine
│   │   └── repo_scanner.py       # Risk-triaged full-repo scanner + SHA-256 cache
│   └── ui/
│       ├── nn_graph.py           # Interactive dark circular neural graph canvas
│       └── repo_scan_tab.py      # Full Repo Bug Scan Streamlit tab
├── tests/
│   └── sample_repo/              # Built-in sample buggy repository for demos & benchmarks
├── requirements.txt
├── .gitignore
└── LICENSE

## ⚡ Headless CLI & CI Integration

Run FaultLine directly from the terminal or CI pipelines without launching Streamlit:

```bash
# 1. Instant local static + graph risk triage (zero LLM cost)
python cli.py triage . --top 10

# 2. Trace upstream callers and impacted files before editing a symbol
python cli.py blast-radius . src/llm/repo_scanner.py --depth 4

# 3. Pre-commit Git Diff bug scan with SARIF 2.1.0 export & CI gate
python cli.py scan . --mode diff --base-ref HEAD --sarif faultline_report.sarif --fail-on High
```

### What's New in v0.4.0
- **128x Faster Re-Indexing:** SHA-256 node diffing in ChromaDB skips unchanged code automatically.
- **Interactive Blast-Radius HUD:** Toggle **Blast Radius** (or `Shift + Click` any node) in the Neural Graph Explorer to visualize upstream impact ripples by hop distance.
- **SARIF 2.1.0 & Diff Patches:** Export findings directly to VS Code Problems or GitHub Code Scanning with copy-ready unified `diff` patches.
