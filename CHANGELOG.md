# Changelog

All notable changes to **FaultLine** are documented in this file.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and Semantic Versioning.

## [Unreleased]

## [1.0.0] - 2026-12-28

### Added
- Root `LICENSE` (MIT) and `CONTRIBUTING.md`.
- GitHub Actions CI workflow (`.github/workflows/ci.yml`) and PR/Issue templates.
- Consolidated Mermaid architecture diagram in `ARCHITECTURE.md` and `README.md`.

### Changed
- Renamed workspace and project identity from `GraphRAG` to `FaultLine` (`D:\FaultLine`).
- Expanded `requirements.txt` and `pyproject.toml` dependencies for Studio, CLI, MCP, graph visualization, and `pytest`.
- Reinstalled `faultline` in editable mode inside `.venv`.

### Fixed
- Cleared leftover `D:\GraphRAG` path references and resolved `faultline.exe` lock issues during editable reinstalls.
