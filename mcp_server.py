#!/usr/bin/env python3
"""FaultLine MCP Server — expose GraphRAG triage, blast-radius, scanning, and auto-patching to AI IDEs."""
from __future__ import annotations

import json
import sys
from typing import Any

from cli import _pick_default_model, load_repo_state
from src.llm.auto_patcher import apply_and_verify_patch
from src.llm.repo_scanner import (
    detect_git_changed_files,
    is_logic_code_file,
    rank_files_by_risk,
    run_full_repo_scan,
)
from src.retrieval.blast_radius import compute_blast_radius


def tool_triage_repo(
    repo_path: str = ".",
    top: int = 10,
    include_non_code: bool = False,
) -> dict[str, Any]:
    """Rank repository files by static + call-graph bug risk (zero LLM cost)."""
    repo_state = load_repo_state(repo_path)
    ranked = rank_files_by_risk(repo_state, include_non_code=include_non_code)
    graph = repo_state["graph"]
    return {
        "repo_path": repo_state["repo_path"],
        "nodes": graph.number_of_nodes(),
        "edges": graph.number_of_edges(),
        "total_ranked": len(ranked),
        "top_risky_files": [
            {"file_path": fpath, "risk_score": score}
            for fpath, score in ranked[: max(1, int(top))]
        ],
    }


def tool_blast_radius(
    repo_path: str,
    target: str,
    max_depth: int = 4,
    include_imports: bool = True,
) -> dict[str, Any]:
    """Trace upstream CALLS/IMPORTS callers and impacted files for a symbol or file."""
    repo_state = load_repo_state(repo_path)
    report = compute_blast_radius(
        repo_state,
        target=target,
        max_depth=max(1, int(max_depth)),
        include_imports=include_imports,
    )
    return report.to_dict()


def tool_scan_repo(
    repo_path: str = ".",
    mode: str = "diff",
    base_ref: str = "HEAD",
    top: int = 5,
    model: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run a Graph-aware Ollama bug scan ('diff', 'smart', or 'deep')."""
    repo_state = load_repo_state(repo_path)
    chosen_model = _pick_default_model(model)

    if mode == "diff":
        diff_info = detect_git_changed_files(repo_state, base_ref=base_ref, include_untracked=True)
        if diff_info["error"]:
            return {"error": diff_info["error"], "findings": []}
        targets = [f for f in diff_info["matched_scannable"] if is_logic_code_file(f)]
        mode_tag = f"git-diff:{base_ref}"
    elif mode == "deep":
        targets = [f for f, _ in rank_files_by_risk(repo_state, include_non_code=False)]
        mode_tag = "deep"
    else:
        ranked = rank_files_by_risk(repo_state, include_non_code=False)
        targets = [f for f, _ in ranked[: max(1, int(top))]]
        mode_tag = f"smart-top-{top}"

    if not targets:
        return {
            "model": chosen_model,
            "scan_mode": mode_tag,
            "files_scanned": 0,
            "findings": [],
            "errors": [],
        }

    result = run_full_repo_scan(
        repo_state=repo_state,
        model_name=chosen_model,
        selected_files=targets,
        include_graph_context=True,
        use_cache=use_cache,
        scan_mode=mode_tag,
    )
    return {
        "model": result.model,
        "scan_mode": result.scan_mode,
        "files_scanned": result.files_scanned,
        "chunks_scanned": result.chunks_scanned,
        "cache_hits": result.cache_hits,
        "duration_sec": result.duration_sec,
        "findings": [b.__dict__ for b in result.findings],
        "errors": result.errors,
    }


def tool_apply_verified_patch(
    repo_path: str,
    file_path: str,
    diff_patch: str,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Apply a unified diff patch, verify with pytest, and auto-revert if tests fail."""
    res = apply_and_verify_patch(
        repo_root=repo_path,
        file_path=file_path,
        diff_patch=diff_patch,
        dry_run=dry_run,
    )
    return {
        "applied": res.applied,
        "verified": res.verified,
        "reverted": res.reverted,
        "file_path": res.file_path,
        "message": res.message,
        "test_output": res.test_output,
    }


def create_mcp_server() -> Any:
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        raise RuntimeError(
            "The 'mcp' package is not installed. Run: pip install -e \".[mcp]\""
        ) from exc

    mcp = FastMCP("FaultLine")

    @mcp.tool()
    def triage_repo(repo_path: str = ".", top: int = 10, include_non_code: bool = False) -> str:
        """Rank repository files by static + call-graph bug risk (zero LLM cost)."""
        return json.dumps(tool_triage_repo(repo_path, top, include_non_code), indent=2)

    @mcp.tool()
    def blast_radius(
        repo_path: str,
        target: str,
        max_depth: int = 4,
        include_imports: bool = True,
    ) -> str:
        """Trace upstream callers and impacted files before modifying a symbol or file."""
        return json.dumps(tool_blast_radius(repo_path, target, max_depth, include_imports), indent=2)

    @mcp.tool()
    def scan_repo(
        repo_path: str = ".",
        mode: str = "diff",
        base_ref: str = "HEAD",
        top: int = 5,
        model: str | None = None,
    ) -> str:
        """Run a local Graph-aware Ollama bug scan ('diff', 'smart', or 'deep')."""
        return json.dumps(tool_scan_repo(repo_path, mode, base_ref, top, model), indent=2)

    @mcp.tool()
    def apply_verified_patch(
        repo_path: str,
        file_path: str,
        diff_patch: str,
        dry_run: bool = False,
    ) -> str:
        """Apply a unified diff patch, verify with pytest, and auto-revert on test failure."""
        return json.dumps(tool_apply_verified_patch(repo_path, file_path, diff_patch, dry_run), indent=2)

    return mcp


def main() -> int:
    try:
        server = create_mcp_server()
        server.run(transport="stdio")
        return 0
    except Exception as exc:
        print(f"[FaultLine MCP ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
