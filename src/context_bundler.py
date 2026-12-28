from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.llm.repo_scanner import (
    _collect_cross_file_callees,
    _extract_file_imports,
    _group_nodes_by_file,
    _normalize_rel_path,
    _truncate_at_line_boundary,
    extract_nx_graph,
    is_logic_code_file,
    is_test_file,
    rank_files_by_risk,
)
from src.pr_reviewer import RISK_ORDER, collect_pr_changed_files
from src.retrieval.blast_radius import BlastRadiusReport, compute_blast_radius

FENCE = "`" * 3


@dataclass
class BundledFileContext:
    file_path: str
    risk_score: float
    blast: BlastRadiusReport
    imports_block: str = ""
    cross_file_callees: str = ""
    git_diff: str = ""
    numbered_code: str = ""


@dataclass
class ReviewDossier:
    repo_path: str
    mode: str
    base_ref: str
    overall_blast_risk: str = "Low"
    files: list[BundledFileContext] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration_sec: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "mode": self.mode,
            "base_ref": self.base_ref,
            "overall_blast_risk": self.overall_blast_risk,
            "duration_sec": self.duration_sec,
            "skipped_files": self.skipped_files,
            "errors": self.errors,
            "files": [
                {
                    "file_path": item.file_path,
                    "risk_score": item.risk_score,
                    "blast_risk": item.blast.risk_level,
                    "impacted_files": item.blast.impacted_files,
                    "impacted_nodes": [
                        {
                            "name": n.name,
                            "file_path": n.file_path,
                            "start_line": n.start_line,
                            "hop": n.hop,
                            "relation": n.relation,
                        }
                        for n in item.blast.impacted_nodes
                    ],
                    "imports": item.imports_block,
                    "cross_file_callees": item.cross_file_callees,
                    "git_diff": item.git_diff,
                    "numbered_code": item.numbered_code,
                }
                for item in self.files
            ],
        }


def _get_file_git_diff(repo_root: Path, file_path: str, base_ref: str, max_chars: int) -> str:
    """Fetch unified Git diff hunks for a single file against base_ref."""
    for diff_spec in (base_ref, f"{base_ref}...HEAD"):
        try:
            proc = subprocess.run(
                ["git", "diff", "-U3", diff_spec, "--", file_path],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return _truncate_at_line_boundary(
                    proc.stdout.strip(),
                    max_chars,
                    suffix="\n# ... (diff truncated)",
                )
        except Exception:
            continue
    return ""


def _read_numbered_source(repo_root: Path, file_path: str, max_chars: int) -> str:
    root_resolved = repo_root.resolve()
    target = (root_resolved / file_path).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError:
        return ""
    if not target.is_file():
        return ""
    try:
        raw = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    numbered = "\n".join(f"L{idx}: {line}" for idx, line in enumerate(raw.splitlines(), start=1))
    return _truncate_at_line_boundary(
        numbered,
        max_chars,
        suffix="\n# ... (file truncated at line boundary)",
    )


def build_review_dossier(
    repo_state: dict[str, Any],
    mode: str = "diff",
    base_ref: str = "HEAD",
    files: list[str] | None = None,
    top: int = 5,
    max_depth: int = 4,
    include_untracked: bool = True,
    include_tests: bool = False,
    max_file_chars: int = 6000,
    max_diff_chars: int = 4000,
) -> ReviewDossier:
    """Assemble a zero-LLM GraphRAG review dossier for any host AI platform."""
    t0 = time.perf_counter()
    repo_root = Path(repo_state["repo_path"]).resolve()
    dossier = ReviewDossier(
        repo_path=str(repo_root),
        mode=mode,
        base_ref=base_ref,
    )

    graph = extract_nx_graph(repo_state)
    grouped = _group_nodes_by_file(graph) if graph is not None else {}
    risk_map = {
        _normalize_rel_path(fp): float(score)
        for fp, score in rank_files_by_risk(repo_state, include_non_code=True)
    }

    graph_lookup: dict[str, str] = {}
    for gf in grouped:
        graph_lookup[_normalize_rel_path(gf)] = gf

    raw_candidates: list[str] = []
    if mode == "files" or files:
        raw_candidates = [_normalize_rel_path(f) for f in (files or []) if f.strip()]
    elif mode == "smart":
        ranked = rank_files_by_risk(repo_state, include_non_code=False)
        filtered = [
            _normalize_rel_path(fp)
            for fp, _ in ranked
            if include_tests or not is_test_file(fp)
        ]
        raw_candidates = filtered[: max(1, int(top))]
    else:
        changed, git_err = collect_pr_changed_files(
            repo_root,
            base_ref=base_ref,
            include_untracked=include_untracked,
        )
        if git_err:
            dossier.errors.append(git_err)
            dossier.duration_sec = round(time.perf_counter() - t0, 2)
            return dossier
        raw_candidates = changed

    selected: list[str] = []
    for rel in raw_candidates:
        norm = _normalize_rel_path(rel)
        if mode != "files" and (not is_logic_code_file(norm) or (not include_tests and is_test_file(norm))):
            dossier.skipped_files.append(norm)
            continue
        if norm not in selected:
            selected.append(norm)

    for rel in selected:
        matched_graph_key = graph_lookup.get(rel)
        if matched_graph_key is None:
            for norm_k, orig_k in graph_lookup.items():
                if norm_k.endswith("/" + rel) or rel.endswith("/" + norm_k):
                    matched_graph_key = orig_k
                    break

        target_for_blast = matched_graph_key or rel
        blast = compute_blast_radius(
            repo_state,
            target=target_for_blast,
            max_depth=max(1, int(max_depth)),
            include_imports=True,
        )
        if blast.error and target_for_blast == rel:
            blast = BlastRadiusReport(
                query=rel,
                seed_nodes=[],
                seed_files=[rel],
                max_depth=max(1, int(max_depth)),
                risk_level="Low",
            )

        imports_block = (
            _extract_file_imports(repo_root, graph, matched_graph_key or rel)
            if graph is not None
            else ""
        )

        cross_callees = ""
        if graph is not None and matched_graph_key and matched_graph_key in grouped:
            node_ids = [nid for nid, _ in grouped[matched_graph_key]]
            cross_callees = _collect_cross_file_callees(
                graph,
                matched_graph_key,
                node_ids,
                max_callees=5,
            )

        git_diff = (
            _get_file_git_diff(repo_root, rel, base_ref, max_diff_chars)
            if mode == "diff"
            else ""
        )
        numbered_code = _read_numbered_source(repo_root, rel, max_file_chars)
        score = risk_map.get(
            _normalize_rel_path(matched_graph_key) if matched_graph_key else rel,
            risk_map.get(rel, 0.0),
        )

        dossier.files.append(
            BundledFileContext(
                file_path=rel,
                risk_score=score,
                blast=blast,
                imports_block=imports_block,
                cross_file_callees=cross_callees,
                git_diff=git_diff,
                numbered_code=numbered_code,
            )
        )

    dossier.files.sort(
        key=lambda item: (
            RISK_ORDER.get(item.blast.risk_level, 9),
            -item.risk_score,
            item.file_path,
        )
    )
    if dossier.files:
        worst = min(dossier.files, key=lambda item: RISK_ORDER.get(item.blast.risk_level, 9))
        dossier.overall_blast_risk = worst.blast.risk_level

    dossier.duration_sec = round(time.perf_counter() - t0, 2)
    return dossier


def render_dossier_markdown(dossier: ReviewDossier, agent_mode: bool = False) -> str:
    """Render a platform-agnostic automated review prompt + GraphRAG context dossier."""
    lines = [
        "# FaultLine GraphRAG Code Review Dossier",
        "",
        "## Review Instructions (For Host Model)",
        "Act as a strict senior code reviewer using the GraphRAG context below.",
        "- Report **REAL bugs only**: logic errors, crashes/None dereferences, security issues, race conditions, off-by-one errors, or breaking upstream caller contracts.",
        "- Do **NOT** report style nitpicks, missing docstrings, formatting, or imports already shown in `File Imports`.",
        "- Pay special attention to the **Upstream Blast-Radius Callers** and **Cross-File Callees** before approving signature or return-value changes.",
        "- For every confirmed bug, output: **Severity** (`Critical`/`High`/`Medium`/`Low`), **File & Line Range**, **Why it breaks**, and a compact unified **`diff` patch** (`- old` / `+ new`).",
        "- If the code is clean, reply with a concise approval summary and `0 findings`.",
    ]

    if agent_mode:
        lines.append(
            "- **Verified Patching Available:** Before editing a file directly, you can apply and test any fix with "
            "`faultline apply-patch . --file <path> --patch-file <diff_file>` (runs `pytest` and auto-reverts on failure)."
        )

    lines.extend(
        [
            "",
            "## Scope & Blast-Radius Summary",
            f"- **Repository:** `{dossier.repo_path}`",
            f"- **Mode:** `{dossier.mode}` | **Base Ref:** `{dossier.base_ref}` | **Overall Blast Risk:** `{dossier.overall_blast_risk}` | **Built in:** `{dossier.duration_sec}s`",
            f"- **Files Audited:** `{len(dossier.files)}` (skipped `{len(dossier.skipped_files)}` non-logic/test files)",
            "",
        ]
    )

    if not dossier.files:
        lines.append("> No matching logic files to review for this scope.")
        if dossier.errors:
            lines.append("")
            lines.append("### Errors")
            for err in dossier.errors:
                lines.append(f"- {err}")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "| File | Static Risk | Blast Risk | Upstream Callers | External Files Hit |",
            "| :--- | :---: | :---: | :---: | :---: |",
        ]
    )
    for item in dossier.files:
        lines.append(
            f"| `{item.file_path}` | `{item.risk_score:.1f}` | `{item.blast.risk_level}` | "
            f"`{len(item.blast.impacted_nodes)}` | `{len(item.blast.impacted_files)}` |"
        )
    lines.append("")

    for idx, item in enumerate(dossier.files, start=1):
        lines.extend(
            [
                "---",
                f"## File {idx}: `{item.file_path}` (Blast Risk: {item.blast.risk_level} | Risk Score: {item.risk_score:.1f})",
                "",
            ]
        )

        if item.blast.impacted_nodes:
            lines.append("### Upstream Blast-Radius Callers")
            for node in item.blast.impacted_nodes[:15]:
                lines.append(
                    f"- Hop {node.hop} (`{node.relation}`): `{node.file_path}:L{node.start_line}` -> `{node.name}`"
                )
            if len(item.blast.impacted_nodes) > 15:
                lines.append(f"- ...and {len(item.blast.impacted_nodes) - 15} more callers")
            lines.append("")

        if item.cross_file_callees:
            lines.append("### Cross-File Callees (1-Hop Dependencies)")
            lines.append(f"{FENCE}text")
            lines.append(item.cross_file_callees)
            lines.append(FENCE)
            lines.append("")

        if item.imports_block:
            lines.append("### File Imports (Already Imported)")
            lines.append(f"{FENCE}python")
            lines.append(item.imports_block)
            lines.append(FENCE)
            lines.append("")

        if item.git_diff:
            lines.append(f"### Git Diff (`{dossier.base_ref}`)")
            lines.append(f"{FENCE}diff")
            lines.append(item.git_diff)
            lines.append(FENCE)
            lines.append("")

        if item.numbered_code:
            lines.append("### Line-Numbered Source")
            lines.append(f"{FENCE}text")
            lines.append(item.numbered_code)
            lines.append(FENCE)
            lines.append("")

    return "\n".join(lines) + "\n"


def copy_to_clipboard(text: str) -> tuple[bool, str]:
    """Copy dossier text to the OS clipboard using native system utilities (zero dependencies)."""
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
                    "Set-Clipboard -Value ([Console]::In.ReadToEnd())",
                ],
                input=text,
                text=True,
                encoding="utf-8",
                capture_output=True,
                timeout=10,
            )
            if proc.returncode == 0:
                return True, "Copied GraphRAG review dossier to Windows clipboard."
        except Exception:
            pass
        try:
            subprocess.run(["clip"], input=text.encode("utf-16le"), check=True, timeout=10)
            return True, "Copied GraphRAG review dossier to Windows clipboard."
        except Exception as exc:
            return False, f"Clipboard copy failed: {exc}"

    if sys.platform == "darwin" and shutil.which("pbcopy"):
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, timeout=10)
        return True, "Copied GraphRAG review dossier to macOS clipboard."

    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, input=text.encode("utf-8"), check=True, timeout=10)
            return True, f"Copied GraphRAG review dossier via {cmd[0]}."

    return False, "No clipboard utility found on this system (use --out to save to a file)."