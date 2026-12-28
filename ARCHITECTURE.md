# FaultLine Architecture

## System Overview

```mermaid
flowchart LR
    subgraph Inputs["Inputs & Local Models"]
        REPO["Source Codebase"]
        OLLAMA["Ollama & Local Embeddings"]
    end

    subgraph Indexing["Parsing & Storage"]
        TS["Tree-sitter & AST Parser"]
        NX["NetworkX Graph"]
        CHROMA["ChromaDB Index"]
    end

    subgraph Engine["Localization & Evaluation"]
        RAG["Hybrid GraphRAG Engine"]
        BENCH["Benchmark Suite"]
    end

    subgraph Interfaces["Delivery Surfaces"]
        STUDIO["FaultLine Studio (:8420)"]
        CLI["Headless CLI"]
        MCP["MCP Server"]
    end

    REPO --> TS --> NX --> RAG
    TS --> CHROMA --> RAG
    OLLAMA -.-> CHROMA
    OLLAMA -.-> RAG
    RAG --> BENCH
    RAG --> STUDIO
    RAG --> CLI
    RAG --> MCP
    BENCH --> STUDIO
```

## Core Components

* **Parsing (`src/`):** Extracts functions, classes, imports, and call edges across repositories.
* **Graph & Vector Store (`data/`):** Pairs NetworkX dependency traversal with ChromaDB semantic retrieval.
* **Interfaces (`app.py`, `cli.py`, `mcp_server.py`, `web/`):** Exposes Studio, CLI triage/SARIF commands, and MCP tools over local state.
