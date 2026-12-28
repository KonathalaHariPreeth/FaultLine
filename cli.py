~~#!/usr/bin/env python3
"""FaultLine Headless CLI — GraphRAG triage, blast-radius, context bundling, PR review, and bug auditing."""
from __future__ import annotations

import argparse
import importlib
import json~
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any

import networkx as nx

from src.context_bundler import build_review_dossier, copy_to_clipboard, render_dossier_markdown
from src.git_hook import install_pre_commit_hook, uninstall_pre_commit_hook
from src.llm.auto_patcher import apply_and_verify_patch
from src.llm.generator import list_local_models
from src.llm.repo_scanner import (
    SEVERITY_ORDER,
    build_markdown_report,
    build_sarif_report,
    detect_git_changed_files,
    is_logic_code_file,
    is_test_file,
    rank_files_by_risk,
    run_full_repo_scan,
)
from src.parser.ast_parser import ParsedRepository, parse_repository
from src.platform_adapters import (
    SUPPORTED_PLATFORMS,
    install_platform_adapters,
    remove_platform_adapters,
)
from src.pr_reviewer import RISK_ORDER, generate_pr_review, render_pr_comment, render_pr_sarif
from src.retrieval.blast_radius import compute_blast_radius

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _try_existing_graph_builder(parsed: ParsedRepository) -> nx.DiGraph | None:
    """Use the project's native Knowledge Graph builder when available."""
    candidates = [
        ("src.graph.knowledge_graph", ("CodeKnowledgeGraph",)),
        ("src.retrieval.knowledge_graph", ("CodeKnowledgeGraph", "KnowledgeGraph", "build_knowledge_graph", "build_graph")),
        ("src.retrieval.graph_builder", ("CodeKnowledgeGraph", "KnowledgeGraph", "build_knowledge_graph", "build_graph")),
        ("src.retrieval.code_graph", ("CodeGraph", "CodeKnowledgeGraph", "build_code_graph", "build_graph")),
        ("src.retrieval.graph_store", ("CodeGraphStore", "GraphStore", "build_graph")),
    ]
    for mod_name, attr_names in candidates:
        try:
            mod = importlib.import_module(mod_name)
        except Exception:
            continue
        for attr in attr_names:
            obj = getattr(mod, attr, None)
            if obj is None:
                continue
            try:
                if isinstance(obj, type):
                    inst = obj()
                    for method_name in ("build_from_parsed_repo", "build", "from_parsed_repo", "add_parsed_repo"):
                        if hasattr(inst, method_name):
                            getattr(inst, method_name)(parsed)
                            break
                    g = getattr(inst, "graph", inst)
                else:
                    res = obj(parsed)
                    g = getattr(res, "graph", res)
                if isinstance(g, (nx.DiGraph, nx.Graph)) and g.number_of_nodes() > 0:
                    return g
            except Exception:
                continue
    return None


def _build_graph_fallback(parsed: ParsedRepository) -> nx.DiGraph:
    """Build a NetworkX DiGraph directly from ParsedRepository nodes/edges."""
    g = nx.DiGraph()
    by_name: dict[str, list[str]] = defaultdict(list)

    for node in parsed.nodes:
        code = getattr(node, "source_code", "") or getattr(node, "code", "") or ""
        g.add_node(
            node.node_id,
            name=node.name,
            node_type=node.node_type,
            file_path=node.file_path,
            start_line=int(getattr(node, "start_line", 1) or 1),
            end_line=int(getattr(node, "end_line", 1) or 1),
            signature=getattr(node, "signature", "") or "",
            docstring=getattr(node, "docstring", "") or "",
            parent_id=getattr(node, "parent_id", None) or "",
            code=code,
            source_code=code,
        )
        if node.node_type in ("function", "method", "class") and node.name:
            by_name[node.name].append(node.node_id)

    has_calls = False
    for edge in getattr(parsed, "edges", []) or []:
        if isinstance(edge, tuple) and len(edge) >= 2:
            src, dst = edge[0], edge[1]
            rel = edge[2] if len(edge) >= 3 else "CALLS"
        elif isinstance(edge, dict):
            src = edge.get("source") or edge.get("src") or edge.get("from_id")
            dst = edge.get("target") or edge.get("dst") or edge.get("to_id")
            rel = edge.get("relation") or edge.get("edge_type") or "CALLS"
        else:
            src = getattr(edge, "source", None) or getattr(edge, "src", None) or getattr(edge, "from_id", None)
            dst = getattr(edge, "target", None) or getattr(edge, "dst", None) or getattr(edge, "to_id", None)
            rel = getattr(edge, "relation", None) or getattr(edge, "edge_type", None) or "CALLS"
        if src and dst and src in g and dst in g:
            g.add_edge(src, dst, relation=str(rel))
            if str(rel).upper() == "CALLS":
                has_calls = True

    for node in parsed.nodes:
        parent_id = getattr(node, "parent_id", None)
        if parent_id and parent_id in g and not g.has_edge(parent_id, node.node_id):
            g.add_edge(parent_id, node.node_id, relation="DEFINES")

        if not has_calls:
            for called in getattr(node, "calls", None) or []:
                short = str(called).split(".")[-1]
                targets = by_name.get(short, [])
                if not targets:
                    continue
                same_file = [t for t in targets if g.nodes[t].get("file_path") == node.file_path]
                chosen = same_file[0] if same_file else (targets[0] if len(targets) <= 3 else None)
                if chosen and chosen != node.node_id:
                    g.add_edge(node.node_id, chosen, relation="CALLS")

    return g


def load_repo_state(repo_path: str | Path) -> dict[str, Any]:
    target = Path(repo_path).resolve()
    if not target.exists():
        raise FileNotFoundError(f"Repository path does not exist: {target}")

    parsed = parse_repository(target)
    graph = _try_existing_graph_builder(parsed) or _build_graph_fallback(parsed)
    return {
        "repo_path": str(target),
        "parsed": parsed,
        "graph": graph,
    }


def _pick_default_model(requested: str | None) -> str:
    if requested:
        return requested
    models = list_local_models()
    if not models:
        raise RuntimeError(
            "No local Ollama models found. Start Ollama and pull a model (e.g., `ollama pull qwen2.5-coder:3b`)."
        )
    for hint in ("qwen2.5-coder:3b", "e2b", "3b", "4b", "1.5b"):
        match = next((m for m in models if hint in m.lower()), None)
        if match:
            return match
    return models[0]


def cmd_triage(args: argparse.Namespace) -> int:
    repo_state = load_repo_state(args.repo)
    ranked = rank_files_by_risk(repo_state, include_non_code=args.include_non_code)

    if args.json:
        payload = [{"file_path": f, "risk_score": s} for f, s in ranked[: args.top]]
        print(json.dumps(payload, indent=2))
        return 0

    graph = repo_state["graph"]
    print(f"FaultLine Risk Triage | {repo_state['repo_path']}")
    print(f"Graph: {graph.number_of_nodes()} nodes, {graph.number_of_edges()} edges | Ranked logic files: {len(ranked)}\n")
    if not ranked:
        print("No scannable logic files found.")
        return 0

    print(f"{'Rank':<6}{'Risk':<8}File")
    print("-" * 64)
    for idx, (fpath, score) in enumerate(ranked[: args.top], start=1):
        print(f"#{idx:<5}{score:<8}{fpath}")
    return 0


def cmd_blast_radius(args: argparse.Namespace) -> int:
    repo_state = load_repo_state(args.repo)
    report = compute_blast_radius(
        repo_state,
        target=args.target,
        max_depth=args.depth,
        include_imports=not args.calls_only,
    )

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
        return 1 if report.error else 0

    if report.error:
        print(f"[ERROR] {report.error}", file=sys.stderr)
        return 1

    print(f"FaultLine Blast-Radius Analysis | Target: {report.query}")
    print(f"Risk Level: {report.risk_level} | Impacted Files: {len(report.impacted_files)} | Upstream Symbols: {len(report.impacted_nodes)}")
    print(f"Seed Nodes ({len(report.seed_nodes)}): {', '.join(report.seed_nodes[:5])}")
    if len(report.seed_nodes) > 5:
        print(f"  ... (+{len(report.seed_nodes) - 5} more in target file)")
    print()

    if not report.impacted_nodes:
        print("No upstream callers or importers detected within the graph.")
        return 0

    print(f"{'Hop':<5}{'Rel':<9}{'File & Line':<42}Symbol")
    print("-" * 82)
    for item in report.impacted_nodes:
        loc = f"{item.file_path}:L{item.start_line}"
        print(f"{item.hop:<5}{item.relation:<9}{loc:<42}{item.name}")

    print("\nImpacted External Files:")
    if report.impacted_files:
        for f in report.impacted_files:
            print(f"  - {f}")
    else:
        print("  (impact contained within seed file)")
    return 0


def cmd_scan(args: argparse.Namespace) -> int:
    repo_state = load_repo_state(args.repo)
    model = _pick_default_model(args.model)

    mode = args.mode
    if mode == "diff":
        diff_info = detect_git_changed_files(
            repo_state,
            base_ref=args.base_ref,
            include_untracked=not args.no_untracked,
        )
        if diff_info["error"]:
            print(f"[ERROR] Git Diff unavailable: {diff_info['error']}", file=sys.stderr)
            return 1
        targets = [f for f in diff_info["matched_scannable"] if is_logic_code_file(f)]
        if not args.include_tests:
            targets = [f for f in targets if not is_test_file(f)]
        mode_tag = f"git-diff:{args.base_ref}"
    elif mode == "deep":
        targets = [f for f, _ in rank_files_by_risk(repo_state, include_non_code=False)]
        if not args.include_tests:
            targets = [f for f in targets if not is_test_file(f)]
        mode_tag = "deep"
    else:
        ranked = rank_files_by_risk(repo_state, include_non_code=False)
        targets = [f for f, _ in ranked if args.include_tests or not is_test_file(f)][: args.top]
        mode_tag = f"smart-top-{args.top}"

    if not targets:
        print(f"FaultLine ({mode_tag}): No matching files to scan.")
        return 0

    print(f"FaultLine Scan | Mode: {mode_tag} | Model: {model} | Files: {len(targets)}")

    def _on_progress(step: int, total: int, fpath: str, from_cache: bool) -> None:
        tag = "cached" if from_cache else "auditing"
        print(f"  [{step}/{total}] ({tag}) {fpath}", flush=True)

    result = run_full_repo_scan(
        repo_state=repo_state,
        model_name=model,
        selected_files=targets,
        include_graph_context=not args.no_graph,
        use_thinking=args.think,
        use_cache=not args.no_cache,
        progress_cb=_on_progress,
        scan_mode=mode_tag,
    )

    print()
    print(
        f"Completed in {result.duration_sec}s | Findings: {len(result.findings)} "
        f"| Cache hits: {result.cache_hits}/{result.chunks_scanned}"
    )

    if result.findings:
        print("-" * 82)
        for i, b in enumerate(result.findings, start=1):
            print(f"{i}. [{b.severity.upper()}] {b.title}")
            print(f"   Location: {b.file_path} ({b.lines}) | Symbol: {b.symbol}")
            print(f"   Why: {b.explanation}")
            print(f"   Fix: {b.fix}")
            if b.diff_patch:
                print("   Diff:")
                for dline in b.diff_patch.splitlines():
                    print(f"     {dline}")
            print()

    if result.errors:
        print("Errors encountered:", file=sys.stderr)
        for err in result.errors:
            print(f"  - {err}", file=sys.stderr)

    if args.md:
        out_md = Path(args.md)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(build_markdown_report(result), encoding="utf-8")
        print(f"Saved Markdown report -> {out_md}")

    if args.sarif:
        out_sarif = Path(args.sarif)
        out_sarif.parent.mkdir(parents=True, exist_ok=True)
        out_sarif.write_text(build_sarif_report(result), encoding="utf-8")
        print(f"Saved SARIF 2.1.0 report -> {out_sarif}")

    if args.fail_on:
        threshold = SEVERITY_ORDER[args.fail_on]
        breaches = [b for b in result.findings if SEVERITY_ORDER.get(b.severity, 9) <= threshold]
        if breaches:
            print(
                f"CI Gate Failed: {len(breaches)} finding(s) at or above '{args.fail_on}' severity.",
                file=sys.stderr,
            )
            return 2

    return 0


def cmd_install_hook(args: argparse.Namespace) -> int:
    res = install_pre_commit_hook(
        repo_path=args.repo,
        fail_on=args.fail_on,
        model=args.model,
        include_untracked=args.include_untracked,
        force=args.force,
    )
    stream = sys.stdout if res["ok"] else sys.stderr
    print(res["message"], file=stream)
    return 0 if res["ok"] else 1


def cmd_uninstall_hook(args: argparse.Namespace) -> int:
    res = uninstall_pre_commit_hook(repo_path=args.repo, force=args.force)
    stream = sys.stdout if res["ok"] else sys.stderr
    print(res["message"], file=stream)
    return 0 if res["ok"] else 1


def cmd_pr_review(args: argparse.Namespace) -> int:
    repo_state = load_repo_state(args.repo)
    report = generate_pr_review(
        repo_state=repo_state,
        base_ref=args.base_ref,
        max_depth=args.depth,
        include_untracked=args.include_untracked,
        llm_provider=args.llm,
        model=args.model,
        max_llm_files=args.max_llm_files,
    )

    comment_md = render_pr_comment(report)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(comment_md, encoding="utf-8")
        print(f"Saved PR review comment -> {out_path}")

    if args.sarif:
        sarif_path = Path(args.sarif)
        sarif_path.parent.mkdir(parents=True, exist_ok=True)
        sarif_path.write_text(render_pr_sarif(report), encoding="utf-8")
        print(f"Saved SARIF 2.1.0 report -> {sarif_path}")

    if args.json:
        print(json.dumps(report.to_dict(), indent=2))
    elif not args.out:
        print(comment_md)

    if args.fail_on and report.findings:
        threshold = SEVERITY_ORDER[args.fail_on]
        breaches = [b for b in report.findings if SEVERITY_ORDER.get(b.severity, 9) <= threshold]
        if breaches:
            print(
                f"CI Gate Failed: {len(breaches)} finding(s) at or above '{args.fail_on}' severity.",
                file=sys.stderr,
            )
            return 2

    if args.fail_on_blast:
        if RISK_ORDER.get(report.overall_blast_risk, 9) <= RISK_ORDER[args.fail_on_blast]:
            print(
                f"CI Gate Failed: PR blast risk '{report.overall_blast_risk}' meets or exceeds '{args.fail_on_blast}'.",
                file=sys.stderr,
            )
            return 2

    return 0


def cmd_bundle(args: argparse.Namespace) -> int:
    repo_state = load_repo_state(args.repo)
    mode = "files" if args.files else args.mode
    dossier = build_review_dossier(
        repo_state=repo_state,
        mode=mode,
        base_ref=args.base_ref,
        files=args.files,
        top=args.top,
        max_depth=args.depth,
        include_untracked=not args.no_untracked,
        include_tests=args.include_tests,
        max_file_chars=args.max_file_chars,
    )

    if args.format == "json":
        rendered = json.dumps(dossier.to_dict(), indent=2)
    else:
        rendered = render_dossier_markdown(dossier, agent_mode=args.agent_mode)

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
        print(f"Saved GraphRAG dossier ({len(dossier.files)} files) -> {out_path}")

    if args.copy:
        ok, msg = copy_to_clipboard(rendered)
        print(msg, file=sys.stdout if ok else sys.stderr)
        if not ok:
            return 1

    if not args.out and not args.copy:
        print(rendered)

    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    if args.remove:
        res = remove_platform_adapters(repo_path=args.repo, target=args.platform)
    else:
        res = install_platform_adapters(
            repo_path=args.repo,
            target=args.platform,
            base_ref=args.base_ref,
        )
    print(res["message"], file=sys.stdout if res["ok"] else sys.stderr)
    return 0 if res["ok"] else 1


def cmd_apply_patch(args: argparse.Namespace) -> int:
    diff_text = ""
    if args.patch_file:
        if args.patch_file == "-":
            diff_text = sys.stdin.read()
        else:
            diff_text = Path(args.patch_file).read_text(encoding="utf-8")
    elif args.patch:
        diff_text = args.patch
    else:
        print("[ERROR] Provide either --patch or --patch-file (use '-' for stdin).", file=sys.stderr)
        return 1

    res = apply_and_verify_patch(
        repo_root=args.repo,
        file_path=args.file,
        diff_patch=diff_text,
        dry_run=args.dry_run,
    )

    if args.json:
        print(
            json.dumps(
                {
                    "applied": res.applied,
                    "verified": res.verified,
                    "reverted": res.reverted,
                    "file_path": res.file_path,
                    "message": res.message,
                    "test_output": res.test_output,
                },
                indent=2,
            )
        )
    else:
        print(res.message)
        if res.test_output and not res.verified:
            print(res.test_output, file=sys.stderr)

    if args.dry_run:
        return 0 if res.applied else 1
    return 0 if res.verified else 1

def cmd_studio(args: argparse.Namespace) -> int:
    from src.studio_server import run_studio

    run_studio(
        repo_path=args.repo,
        host=args.host,
        port=args.port,
        open_browser=not args.no_browser,
    )
    return 0

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="faultline",
        description="FaultLine — Local-first GraphRAG code triage, blast-radius, context bundler, and bug scanner.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # triage
    p_triage = sub.add_parser("triage", help="Rank repository files by static + graph bug risk (zero LLM).")
    p_triage.add_argument("repo", nargs="?", default=".", help="Path to repository (default: .)")
    p_triage.add_argument("--top", type=int, default=15, help="Max files to display (default: 15)")
    p_triage.add_argument("--include-non-code", action="store_true", help="Include configs/docs")
    p_triage.add_argument("--json", action="store_true", help="Output JSON")
    p_triage.set_defaults(func=cmd_triage)

    # blast-radius
    p_br = sub.add_parser("blast-radius", help="Trace upstream callers and impacted files for a symbol or file.")
    p_br.add_argument("repo", help="Path to repository")
    p_br.add_argument("target", help="Node ID, file path, or symbol name to inspect")
    p_br.add_argument("--depth", type=int, default=4, help="Max reverse-BFS hop depth (default: 4)")
    p_br.add_argument("--calls-only", action="store_true", help="Follow CALLS edges only (ignore IMPORTS)")
    p_br.add_argument("--json", action="store_true", help="Output JSON")
    p_br.set_defaults(func=cmd_blast_radius)

    # scan
    p_scan = sub.add_parser("scan", help="Run a headless Graph-aware Ollama bug scan.")
    p_scan.add_argument("repo", nargs="?", default=".", help="Path to repository (default: .)")
    p_scan.add_argument(
        "--mode",
        choices=["smart", "deep", "diff"],
        default="smart",
        help="smart = top risky files, deep = all logic files, diff = git changed files",
    )
    p_scan.add_argument("--top", type=int, default=5, help="Files to audit in smart mode (default: 5)")
    p_scan.add_argument("--base-ref", default="HEAD", help="Git ref for diff mode (default: HEAD)")
    p_scan.add_argument("--no-untracked", action="store_true", help="Exclude untracked files in diff mode")
    p_scan.add_argument("--include-tests", action="store_true", help="Include test files in scan")
    p_scan.add_argument("--model", default=None, help="Ollama model name (auto-selects local model if omitted)")
    p_scan.add_argument("--md", default=None, help="Write Markdown report to path")
    p_scan.add_argument("--sarif", default=None, help="Write SARIF 2.1.0 report to path")
    p_scan.add_argument(
        "--fail-on",
        choices=["Critical", "High", "Medium", "Low"],
        default=None,
        help="Exit with code 2 if any finding meets or exceeds this severity",
    )
    p_scan.add_argument("--no-graph", action="store_true", help="Disable 1-hop cross-file callee context")
    p_scan.add_argument("--no-cache", action="store_true", help="Ignore SHA-256 disk cache")
    p_scan.add_argument("--think", action="store_true", help="Enable model thinking mode")
    p_scan.set_defaults(func=cmd_scan)

    # bundle
    p_bundle = sub.add_parser(
        "bundle",
        help="Build a zero-LLM GraphRAG review dossier for Antigravity, Claude Code, OpenCode, ChatGPT, or DeepSeek.",
    )
    p_bundle.add_argument("repo", nargs="?", default=".", help="Path to repository (default: .)")
    p_bundle.add_argument(
        "--mode",
        choices=["diff", "smart", "files"],
        default="diff",
        help="diff = git changed files, smart = top risky files, files = explicit paths (default: diff)",
    )
    p_bundle.add_argument("--base-ref", default="HEAD", help="Base Git ref for diff mode (default: HEAD)")
    p_bundle.add_argument("--files", nargs="+", default=None, help="Explicit relative file paths to bundle")
    p_bundle.add_argument("--top", type=int, default=5, help="Files to bundle in smart mode (default: 5)")
    p_bundle.add_argument("--depth", type=int, default=4, help="Max reverse-BFS blast-radius depth (default: 4)")
    p_bundle.add_argument("--max-file-chars", type=int, default=6000, help="Max chars per file source (default: 6000)")
    p_bundle.add_argument("--no-untracked", action="store_true", help="Exclude untracked files in diff mode")
    p_bundle.add_argument("--include-tests", action="store_true", help="Include test files in bundle")
    p_bundle.add_argument("--format", choices=["md", "json"], default="md", help="Output format (default: md)")
    p_bundle.add_argument("--agent-mode", action="store_true", help="Include faultline apply-patch instructions for CLI agents")
    p_bundle.add_argument("--out", default=None, help="Write dossier to file path")
    p_bundle.add_argument("--copy", action="store_true", help="Copy dossier straight to clipboard (for ChatGPT/DeepSeek)")
    p_bundle.set_defaults(func=cmd_bundle)

    # setup
    p_setup = sub.add_parser(
        "setup",
        help="Install zero-daemon native slash commands for Antigravity, Claude Code, OpenCode, or Codex.",
    )
    p_setup.add_argument(
        "platform",
        choices=[*SUPPORTED_PLATFORMS, "all"],
        help="Target platform (antigravity, claude, opencode, codex, or all)",
    )
    p_setup.add_argument("repo", nargs="?", default=".", help="Target repository directory (default: .)")
    p_setup.add_argument("--base-ref", default="HEAD", help="Default Git base ref for reviews (default: HEAD)")
    p_setup.add_argument("--remove", action="store_true", help="Remove FaultLine-managed adapters cleanly")
    p_setup.set_defaults(func=cmd_setup)

    # apply-patch
    p_ap = sub.add_parser(
        "apply-patch",
        help="Apply a unified diff patch, verify with pytest, and auto-revert on test failure.",
    )
    p_ap.add_argument("repo", nargs="?", default=".", help="Path to repository (default: .)")
    p_ap.add_argument("--file", required=True, help="Relative path to target file inside repo")
    p_ap.add_argument("--patch", default=None, help="Inline unified diff text")
    p_ap.add_argument("--patch-file", default=None, help="Path to unified diff file (or '-' for stdin)")
    p_ap.add_argument("--dry-run", action="store_true", help="Check whether the patch matches without modifying disk")
    p_ap.add_argument("--json", action="store_true", help="Output PatchResult as JSON")
    p_ap.set_defaults(func=cmd_apply_patch)

    # install-hook
    p_ih = sub.add_parser("install-hook", help="Install a Git pre-commit hook that runs FaultLine diff scans.")
    p_ih.add_argument("repo", nargs="?", default=".", help="Path to Git repository (default: .)")
    p_ih.add_argument(
        "--fail-on",
        choices=["Critical", "High", "Medium", "Low"],
        default="High",
        help="Block commit if findings meet or exceed this severity (default: High)",
    )
    p_ih.add_argument("--model", default=None, help="Pin a specific Ollama model for pre-commit scans")
    p_ih.add_argument("--include-untracked", action="store_true", help="Also scan untracked files")
    p_ih.add_argument("--force", action="store_true", help="Overwrite an existing custom pre-commit hook")
    p_ih.set_defaults(func=cmd_install_hook)

    # uninstall-hook
    p_uh = sub.add_parser("uninstall-hook", help="Remove the FaultLine-managed Git pre-commit hook.")
    p_uh.add_argument("repo", nargs="?", default=".", help="Path to Git repository (default: .)")
    p_uh.add_argument("--force", action="store_true", help="Remove even if not managed by FaultLine")
    p_uh.set_defaults(func=cmd_uninstall_hook)

    # pr-review
    p_pr = sub.add_parser(
        "pr-review",
        help="Generate an automated PR review comment (triage + blast-radius + optional LLM).",
    )
    p_pr.add_argument("repo", nargs="?", default=".", help="Path to Git repository (default: .)")
    p_pr.add_argument("--base-ref", default="HEAD~1", help="Base Git ref to diff against (default: HEAD~1)")
    p_pr.add_argument("--depth", type=int, default=4, help="Max reverse-BFS blast-radius depth (default: 4)")
    p_pr.add_argument("--include-untracked", action="store_true", help="Include untracked working-tree files")
    p_pr.add_argument(
        "--llm",
        choices=["none", "auto", "ollama", "gemini", "openai"],
        default="none",
        help="Optional LLM audit backend (default: none; auto uses GEMINI_API_KEY/OPENAI_API_KEY if set)",
    )
    p_pr.add_argument("--model", default=None, help="Override LLM model name")
    p_pr.add_argument("--max-llm-files", type=int, default=8, help="Max changed files sent to LLM (default: 8)")
    p_pr.add_argument("--out", default=None, help="Write Markdown PR comment to path")
    p_pr.add_argument("--sarif", default=None, help="Write SARIF 2.1.0 report to path")
    p_pr.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    p_pr.add_argument(
        "--fail-on",
        choices=["Critical", "High", "Medium", "Low"],
        default=None,
        help="Exit 2 if any LLM finding meets or exceeds this severity",
    )
    p_pr.add_argument(
        "--fail-on-blast",
        choices=["Critical", "High", "Medium", "Low"],
        default=None,
        help="Exit 2 if PR blast-radius risk meets or exceeds this level",
    )
    p_pr.set_defaults(func=cmd_pr_review)
    # studio
    p_studio = sub.add_parser(
        "studio",
        help="Launch the FaultLine Studio interactive web workspace (powered by local Ollama).",
    )
    p_studio.add_argument("repo", nargs="?", default=".", help="Path to repository (default: .)")
    p_studio.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_studio.add_argument("--port", type=int, default=8420, help="Port number (default: 8420)")
    p_studio.add_argument("--no-browser", action="store_true", help="Do not auto-open browser tab")
    p_studio.set_defaults(func=cmd_studio)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())