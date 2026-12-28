# Changelog

## [0.4.1] - 2026-12-28

### Added
* **Ask GraphRAG Tab (`/api/ask`)** in FaultLine Studio combining `HybridCodeRetriever` (ChromaDB + NetworkX 2-hop expansion + Cross-Encoder) with local Ollama synthesis and 4-layer **Query Wave** animation in `web/nn_canvas.js`.
* **Benchmark Tab (`/api/benchmark`)** in FaultLine Studio comparing Standard Vector RAG vs. Hybrid GraphRAG on `tests/sample_repo/`.
* **JS / TS / TSX Cross-File Edge Resolution** in `src/parser/polyglot_parser.py` supporting relative imports, `index.*` barrel files, `@/` / `~/` aliases, and `tsconfig.json` / `jsconfig.json` path mappings, ingested into `CodeKnowledgeGraph`.
* **Studio API Unit Tests** covering `/api/nn-graph`, `/api/ask`, and `/api/benchmark` (17 passing tests).

### Fixed
* Fixed missing `import asyncio` and duplicate imports in `src/studio_server.py` that broke `/api/scan/stream` SSE streaming.
* Fixed `_find_ast_classes()` in `src/parser/polyglot_parser.py` returning `None` for `edge_cls`, allowing non-Python repositories to index nodes and edges properly.
* Moved Studio GitHub clones from hidden `.faultline_clones/` to `cloned_repos/` with URL normalization and fast-fail `GIT_TERMINAL_PROMPT=0`.
* Fixed `EMBEDDING_DEVICE = "auto"` PyTorch CPU crash in `config.py` and `_ensure_ml_models()`.
* Fixed path-traversal validation in `src/context_bundler.py`, hidden-file path stripping in `src/pr_reviewer.py`, URL slug collisions in `app.py`, and native `CodeKnowledgeGraph` loading in `cli.py`.
* Removed unused `web/cytoscape.min.js`, generated `data/graphs/*.json` dumps, `faultline_report.sarif`, and local `.code-workspace` files from Git tracking; refreshed `README.md`, `QUICKSTART.md`, and `ARCHITECTURE.md` under the **FaultLine** project name.

## [0.4.0] - 2026-12-26

### Added
* Initial FaultLine Studio web interface (`src/studio_server.py`, `web/nn_canvas.js`), zero-LLM Context Bundler (`src/context_bundler.py`), PR Reviewer (`src/pr_reviewer.py`), MCP server (`mcp_server.py`), and Headless CLI (`cli.py`).