# FaultLine

[![CI](https://github.com/KonathalaHariPreeth/FaultLine/actions/workflows/ci.yml/badge.svg)](https://github.com/KonathalaHariPreeth/FaultLine/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

**100% local multi-language GraphRAG & bug-localization engine** combining AST/Tree-sitter parsing, NetworkX knowledge graphs, ChromaDB vector search, and Ollama with an interactive **Blast-Radius Studio**, headless **CLI**, and **MCP Server**.

<!-- Uncomment after saving a Studio screenshot to docs/assets/studio-preview.png
![FaultLine Studio](docs/assets/studio-preview.png)
-->

## Architecture

```mermaid
flowchart LR
    A[Source Codebase] --> B[Tree-sitter / AST Parser]
    B --> C[NetworkX Call & Dependency Graph]
    B --> D[ChromaDB Vector Index]
    C --> E[Hybrid GraphRAG & Blast-Radius Engine]
    D --> E
    E --> F[FaultLine Studio UI]
    E --> G[Headless CLI]
    E --> H[MCP Server for AI IDEs]
```

## Key Features

* **Hybrid GraphRAG Retrieval:** Combines semantic vector search with multi-hop caller/callee graph traversal for accurate root-cause localization.
* **FaultLine Studio:** Interactive FastAPI web UI (`faultline studio .`) for exploring knowledge graphs, blast radius, and Vector vs. GraphRAG benchmarks.
* **Headless CLI:** Run triage, blast-radius analysis, PR reviews, and SARIF bug audits directly from the terminal.
* **MCP Server:** Expose FaultLine's graph intelligence directly to AI coding IDEs via stdio MCP.
* **100% Local-First:** Runs on consumer hardware with local embeddings and Ollama?no mandatory cloud keys.

## Quickstart

```bash
git clone https://github.com/KonathalaHariPreeth/FaultLine.git
cd FaultLine
python -m venv .venv
# Windows: .venv\Scripts\activate | macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
pip install -e .
```

Launch **FaultLine Studio** on the current repository:

```bash
faultline studio .
```

Then open **http://127.0.0.1:8420** in your browser.

## Documentation

* **[Quickstart Guide](QUICKSTART.md)** ? CLI commands, MCP setup, and configuration.
* **[Architecture](ARCHITECTURE.md)** ? Deep dive into parsing, graph construction, and hybrid retrieval.
* **[Changelog](CHANGELOG.md)** ? Release history and milestones.
* **[Contributing](CONTRIBUTING.md)** ? Development setup and PR guidelines.

## License

Released under the [MIT License](LICENSE).
