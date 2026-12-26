# Changelog

## [0.4.0] - 2026-12-26

### Added
- **SHA-256 Incremental Vector Indexing (`src/retrieval/vector_store.py`):** Per-node content hashing skips unchanged embeddings on repeat runs (~128x faster: 6,975 ms -> 54 ms), automatically prunes deleted/renamed symbols, and supports auto-device GPU batching with VRAM cache release.
- **Git Diff Pre-Commit Scan (`src/llm/repo_scanner.py`, `src/ui/repo_scan_tab.py`):** Audits only modified/untracked Git files against `HEAD`, `main`, or any ref while retaining 1-hop cross-file call-graph context.
- **SARIF 2.1.0 & Unified Diff Patches:** Export scan results as `.sarif` for GitHub Code Scanning / VS Code Problems alongside Markdown reports, plus copy-ready `diff` patch blocks per bug.
- **Reverse-BFS Blast-Radius Engine & Graph HUD (`src/retrieval/blast_radius.py`, `src/ui/nn_graph.py`):** Click **Blast Radius** (or `Shift + Click` any node) to trace upstream `CALLS`/`IMPORTS` callers with animated reverse shockwaves, hop badges (`SRC`/`H1`/`H2`/`H3+`), and a live Impact HUD.
- **Headless CLI (`cli.py`):** Scriptable terminal and CI runner with `triage`, `blast-radius`, and `scan` subcommands (`--mode diff`, `--sarif`, `--md`, and `--fail-on` severity exit gates).
- **Offline Unit Test Suite (`tests/test_faultline_core.py`, `pytest.ini`):** 8 fast offline `pytest` tests covering risk triage, scan caching, SARIF schema, Git Diff detection, blast-radius traversal, and CLI JSON output.

### Fixed
- Enabled `reset=False` across `app.py`, `hybrid_retriever.py`, `generator.py`, and `benchmark.py` so incremental vector caching activates automatically.
- Fixed CSS box-sizing selector and added HTML escaping for generic type signatures in `src/ui/nn_graph.py`.
- Filtered upstream ChromaDB Python 3.14 `asyncio.iscoroutinefunction` deprecation warning in `pytest.ini`.
