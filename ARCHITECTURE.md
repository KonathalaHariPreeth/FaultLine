# ⚡ FaultLine — System Architecture

**FaultLine** is a local-first, multi-language codebase intelligence and bug-localization engine. Standard Vector RAG fails on real-world repositories because a bug's symptom (e.g., an API error or UI crash) rarely shares keywords with the root-cause helper function 1–2 files away. FaultLine solves this by fusing **structural AST/Tree-sitter call graphs** with **dense semantic search**, **cross-encoder re-ranking**, and **VRAM-conscious local LLM auditing**.

---

## 1. High-Level System Pipeline

```mermaid
flowchart TB
    subgraph Ingestion ["1. Universal Ingestion & Parsing"]
        SRC[Codebase Input<br/>Local Folder · GitHub URL · Drag & Drop / .zip]
        PRUNE[os.walk Directory Pruner<br/>Skips .venv, .git, node_modules, binaries, >200KB]
        PY[Python Native AST Parser<br/>src/parser/ast_parser.py]
        POLY[Polyglot Parser<br/>Tree-sitter + Structural Regex Fallback<br/>src/parser/polyglot_parser.py]
        SRC --> PRUNE
        PRUNE -->|.py files| PY
        PRUNE -->|JS/TS/Java/C++/Go/Rust/SQL...| POLY
    end

    subgraph Storage ["2. Dual Indexing Layer"]
        KG[(NetworkX Directed Graph<br/>DEFINES · IMPORTS · CALLS)]
        VDB[(ChromaDB Vector Store<br/>BAAI/bge-small-en-v1.5)]
        PY --> KG & VDB
        POLY --> KG & VDB
    end

    subgraph QueryFlow ["3A. Hybrid GraphRAG Localization (Tab 1)"]
        Q[Bug Symptom / Query] --> VDB
        VDB -->|Top-K Vector Seeds| HOP[1–2 Hop Graph Traversal<br/>Callers & Callees]
        KG --> HOP
        HOP -->|Merged Candidate Pool| RR[Cross-Encoder Re-Ranker<br/>BAAI/bge-reranker-base]
        RR -->|Top-N Ranked Contexts| LLM1[Local Ollama LLM<br/>Streaming Diagnosis]
    end

    subgraph ScanFlow ["3B. Risk-Triaged Repo Bug Scan (Tab 4)"]
        KG --> TRIAGE[Millisecond Risk Triage<br/>Static Sinks + Cross-File Call Count]
        TRIAGE -->|Prioritized Logic Files| CHUNK[VRAM-Aware Chunker<br/>+ 1-Hop Cross-File Callees]
        CHUNK --> CACHE{SHA-256 Cache<br/>ai_cache/scan_cache.json}
        CACHE -->|Hit: ~1ms| FEED[Live Bug Feed & .md Export]
        CACHE -->|Miss| LLM2[Local Ollama Auditor<br/>Strict JSON Output]
        LLM2 --> CACHE
        LLM2 --> FEED
    end

    subgraph UI ["4. Interactive Visualization (Tab 2 & UI)"]
        KG --> CANVAS[60 FPS Circular Neural Graph<br/>HTML5 Canvas · Flow & Radial Layouts]
    end