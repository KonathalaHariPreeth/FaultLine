from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from src.llm.repo_scanner import (
    SEVERITY_ORDER,
    BugFinding,
    RepoScanResult,
    _parse_findings,
    build_sarif_report,
    extract_nx_graph,
    is_logic_code_file,
    is_test_file,
    rank_files_by_risk,
    run_full_repo_scan,
)
from src.retrieval.blast_radius import BlastRadiusReport, compute_blast_radius

PR_COMMENT_MARKER = "<!-- faultline-pr-review -->"
FENCE = "`" * 3
RISK_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}
RISK_BADGE = {
    "Critical": "🔴 Critical",
    "High": "🟠 High",
    "Medium": "🟡 Medium",
    "Low": "🟢 Low",
}


@dataclass
class PRFileReview:
    file_path: str
    risk_score: float
    blast: BlastRadiusReport


@dataclass
class PRReviewReport:
    repo_path: str
    base_ref: str
    changed_files: list[str]
    reviewed_files: list[PRFileReview] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    overall_blast_risk: str = "Low"
    llm_provider: str = "none"
    llm_model: str = ""
    findings: list[BugFinding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    duration_sec: float = 0.0

    def to_scan_result(self) -> RepoScanResult:
        return RepoScanResult(
            model=self.llm_model or f"faultline-pr:{self.llm_provider}",
            files_scanned=len(self.reviewed_files),
            chunks_scanned=len(self.reviewed_files),
            cache_hits=0,
            duration_sec=self.duration_sec,
            scan_mode=f"pr-review:{self.base_ref}",
            findings=self.findings,
            errors=self.errors,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_path": self.repo_path,
            "base_ref": self.base_ref,
            "overall_blast_risk": self.overall_blast_risk,
            "llm_provider": self.llm_provider,
            "llm_model": self.llm_model,
            "duration_sec": self.duration_sec,
            "changed_files": self.changed_files,
            "skipped_files": self.skipped_files,
            "reviewed_files": [
                {
                    "file_path": item.file_path,
                    "risk_score": item.risk_score,
                    "blast_risk": item.blast.risk_level,
                    "impacted_symbol_count": len(item.blast.impacted_nodes),
                    "impacted_file_count": len(item.blast.impacted_files),
                    "impacted_files": item.blast.impacted_files,
                }
                for item in self.reviewed_files
            ],
            "findings": [b.__dict__ for b in self.findings],
            "errors": self.errors,
        }


def _norm_path(path_str: str) -> str:
    cleaned = path_str.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def collect_pr_changed_files(
    repo_root: Path,
    base_ref: str = "HEAD~1",
    include_untracked: bool = False,
) -> tuple[list[str], str | None]:
    """Collect changed file paths for a PR merge-base diff or local working-tree diff."""
    changed: set[str] = set()
    last_err: str | None = None

    # 1. Committed branch diff (merge-base triple-dot works cleanly in GitHub Actions PRs)
    cmds = [
        ["git", "diff", "--name-only", "--diff-filter=ACMR", f"{base_ref}...HEAD"],
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref],
    ]
    any_ok = False
    for cmd in cmds:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0:
                any_ok = True
                for line in proc.stdout.splitlines():
                    cleaned = _norm_path(line)
                    if cleaned:
                        changed.add(cleaned)
            else:
                last_err = proc.stderr.strip() or f"git exited with code {proc.returncode}"
        except FileNotFoundError:
            return [], "git executable not found in PATH."
        except Exception as exc:
            last_err = str(exc)

    # 2. Optional untracked files for local pre-PR checks
    if include_untracked:
        try:
            proc = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            if proc.returncode == 0:
                any_ok = True
                for line in proc.stdout.splitlines():
                    cleaned = _norm_path(line)
                    if cleaned:
                        changed.add(cleaned)
        except Exception:
            pass

    if not any_ok and last_err:
        return [], f"Git diff against '{base_ref}' failed: {last_err}"

    return sorted(changed), None


def _build_file_audit_prompt(
    repo_root: Path,
    file_path: str,
    blast: BlastRadiusReport,
    max_chars: int = 10000,
) -> str:
    full_path = repo_root / file_path
    try:
        raw = full_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""

    numbered_lines = [f"L{idx}: {line}" for idx, line in enumerate(raw.splitlines(), start=1)]
    code_block = "\n".join(numbered_lines)[:max_chars]

    caller_lines = [
        f"- {n.file_path}:L{n.start_line} -> {n.name} (hop {n.hop}, {n.relation})"
        for n in blast.impacted_nodes[:12]
    ]
    caller_ctx = "\n".join(caller_lines) if caller_lines else "(no upstream callers detected)"

    return (
        "You are FaultLine, a strict automated Pull Request code reviewer.\n"
        "Find ONLY real bugs, security vulnerabilities, crashes, race conditions, or breaking contract changes.\n"
        "Do NOT report style nits, docstrings, or speculative issues.\n"
        "Return ONLY a JSON array (or [] if clean) with objects containing:\n"
        '{"severity":"Critical|High|Medium|Low","symbol":"name","lines":"L10-L14",'
        '"title":"short title","explanation":"why it breaks","fix":"how to fix",'
        '"diff_patch":"- old line\\n+ new line"}\n\n'
        f"File: {file_path}\n"
        f"Upstream Callers (Blast Radius = {blast.risk_level}):\n{caller_ctx}\n\n"
        f"Source Code:\n{code_block}\n"
    )


def _call_gemini_api(prompt: str, api_key: str, model: str) -> str:
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{model}:generateContent?key={api_key}"
    )
    body = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.1},
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    candidates = data.get("candidates") or []
    if not candidates:
        return "[]"
    parts = candidates[0].get("content", {}).get("parts") or []
    return "\n".join(p.get("text", "") for p in parts if isinstance(p, dict))


def _call_openai_compat_api(
    prompt: str,
    api_key: str,
    model: str,
    base_url: str,
) -> str:
    endpoint = base_url.rstrip("/") + "/chat/completions"
    body = json.dumps(
        {
            "model": model,
            "temperature": 0.1,
            "messages": [
                {"role": "system", "content": "You are a strict PR bug reviewer. Return JSON only."},
                {"role": "user", "content": prompt},
            ],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    choices = data.get("choices") or []
    if not choices:
        return "[]"
    return str(choices[0].get("message", {}).get("content", "") or "[]")


def _resolve_llm_provider(requested: str, model: str | None) -> tuple[str, str]:
    req = (requested or "none").lower()
    if req == "none":
        return "none", ""
    if req == "gemini" or (req == "auto" and os.environ.get("GEMINI_API_KEY")):
        return "gemini", model or os.environ.get("FAULTLINE_GEMINI_MODEL", "gemini-2.5-flash")
    if req == "openai" or (req == "auto" and os.environ.get("OPENAI_API_KEY")):
        return "openai", model or os.environ.get("FAULTLINE_OPENAI_MODEL", "gpt-4o-mini")
    if req == "ollama":
        return "ollama", model or ""
    # Auto mode with no cloud keys falls back gracefully to deterministic GraphRAG-only review
    return "none", ""


def generate_pr_review(
    repo_state: dict[str, Any],
    base_ref: str = "HEAD~1",
    max_depth: int = 4,
    include_untracked: bool = False,
    llm_provider: str = "none",
    model: str | None = None,
    max_llm_files: int = 8,
) -> PRReviewReport:
    """Analyze a PR diff with static risk triage, reverse-BFS blast radius, and optional LLM audit."""
    t0 = time.perf_counter()
    repo_root = Path(repo_state["repo_path"]).resolve()
    changed_files, git_err = collect_pr_changed_files(
        repo_root,
        base_ref=base_ref,
        include_untracked=include_untracked,
    )

    provider, resolved_model = _resolve_llm_provider(llm_provider, model)
    report = PRReviewReport(
        repo_path=str(repo_root),
        base_ref=base_ref,
        changed_files=changed_files,
        llm_provider=provider,
        llm_model=resolved_model,
    )
    if git_err:
        report.errors.append(git_err)
        report.duration_sec = round(time.perf_counter() - t0, 2)
        return report

    graph = extract_nx_graph(repo_state)
    risk_map = {
        _norm_path(fpath): score
        for fpath, score in rank_files_by_risk(repo_state, include_non_code=True)
    }

    graph_files = set()
    if graph is not None:
        for _, attrs in graph.nodes(data=True):
            fp = _norm_path(str(attrs.get("file_path", "")))
            if fp:
                graph_files.add(fp)

    for fpath in changed_files:
        norm = _norm_path(fpath)
        if not is_logic_code_file(norm) or is_test_file(norm):
            report.skipped_files.append(norm)
            continue

        # Match normalized path in graph (or suffix match if parsed with different prefix)
        target = norm
        if norm not in graph_files:
            suffix = next((gf for gf in graph_files if gf.endswith("/" + norm) or norm.endswith("/" + gf)), None)
            if suffix:
                target = suffix

        blast = compute_blast_radius(repo_state, target=target, max_depth=max_depth, include_imports=True)
        if blast.error and target == norm:
            # New file with no symbols or edges yet -> treat as Low blast risk rather than hard error
            blast = BlastRadiusReport(
                query=norm,
                seed_nodes=[],
                seed_files=[norm],
                max_depth=max_depth,
                risk_level="Low",
            )

        score = float(risk_map.get(target, risk_map.get(norm, 0.0)))
        report.reviewed_files.append(PRFileReview(file_path=norm, risk_score=score, blast=blast))

    report.reviewed_files.sort(
        key=lambda r: (RISK_ORDER.get(r.blast.risk_level, 9), -r.risk_score, r.file_path)
    )

    if report.reviewed_files:
        worst = min(report.reviewed_files, key=lambda r: RISK_ORDER.get(r.blast.risk_level, 9))
        report.overall_blast_risk = worst.blast.risk_level

    # Optional LLM bug & patch audit on the highest-risk changed files
    if provider != "none" and report.reviewed_files:
        audit_subset = report.reviewed_files[: max(1, int(max_llm_files))]
        if provider == "ollama":
            from cli import _pick_default_model

            chosen = _pick_default_model(resolved_model or None)
            report.llm_model = chosen
            scan_res = run_full_repo_scan(
                repo_state=repo_state,
                model_name=chosen,
                selected_files=[r.file_path for r in audit_subset],
                include_graph_context=True,
                use_cache=True,
                scan_mode=f"pr-review:{base_ref}",
            )
            report.findings.extend(scan_res.findings)
            report.errors.extend(scan_res.errors)
        elif provider == "gemini":
            api_key = os.environ.get("GEMINI_API_KEY", "").strip()
            if not api_key:
                report.errors.append("GEMINI_API_KEY is not set; skipped LLM audit.")
            else:
                for item in audit_subset:
                    prompt = _build_file_audit_prompt(repo_root, item.file_path, item.blast)
                    if not prompt:
                        continue
                    try:
                        raw = _call_gemini_api(prompt, api_key, resolved_model)
                        report.findings.extend(_parse_findings(raw, item.file_path))
                    except Exception as exc:
                        report.errors.append(f"Gemini audit failed for {item.file_path}: {exc}")
        elif provider == "openai":
            api_key = os.environ.get("OPENAI_API_KEY", "").strip()
            base_url = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1")
            if not api_key:
                report.errors.append("OPENAI_API_KEY is not set; skipped LLM audit.")
            else:
                for item in audit_subset:
                    prompt = _build_file_audit_prompt(repo_root, item.file_path, item.blast)
                    if not prompt:
                        continue
                    try:
                        raw = _call_openai_compat_api(prompt, api_key, resolved_model, base_url)
                        report.findings.extend(_parse_findings(raw, item.file_path))
                    except Exception as exc:
                        report.errors.append(f"OpenAI-compatible audit failed for {item.file_path}: {exc}")

    report.findings.sort(
        key=lambda b: (SEVERITY_ORDER.get(b.severity, 9), b.file_path, b.lines)
    )
    report.duration_sec = round(time.perf_counter() - t0, 2)
    return report


def render_pr_comment(report: PRReviewReport) -> str:
    """Render an automated Markdown PR review comment with in-place update marker."""
    overall_badge = RISK_BADGE.get(report.overall_blast_risk, report.overall_blast_risk)
    total_callers = sum(len(r.blast.impacted_nodes) for r in report.reviewed_files)
    all_ext_files = sorted({f for r in report.reviewed_files for f in r.blast.impacted_files})

    mode_label = (
        f"GraphRAG + `{report.llm_provider}` (`{report.llm_model}`)"
        if report.llm_provider != "none"
        else "GraphRAG Static + Blast-Radius (zero-LLM)"
    )

    lines = [
        PR_COMMENT_MARKER,
        "## ⚡ FaultLine Automated PR Review",
        "",
        (
            f"**Base Ref:** `{report.base_ref}` · "
            f"**Overall Blast Risk:** {overall_badge} · "
            f"**Mode:** {mode_label} · "
            f"**Time:** `{report.duration_sec}s`"
        ),
        "",
        "### 📊 Summary",
        "| Metric | Value |",
        "| :--- | :--- |",
        f"| Changed Logic Files Audited | `{len(report.reviewed_files)}` (skipped `{len(report.skipped_files)}` non-logic) |",
        f"| Upstream Callers Impacted | `{total_callers}` across `{len(all_ext_files)}` external file(s) |",
        f"| Bug Findings | `{len(report.findings)}` |",
        "",
    ]

    if report.reviewed_files:
        lines.extend(
            [
                "### 🧭 Risk Triage & Blast-Radius Walkthrough",
                "| File | Static Risk | Blast Risk | Upstream Callers | External Files Hit |",
                "| :--- | :---: | :---: | :---: | :---: |",
            ]
        )
        for item in report.reviewed_files:
            badge = RISK_BADGE.get(item.blast.risk_level, item.blast.risk_level)
            lines.append(
                f"| `{item.file_path}` | `{item.risk_score:.1f}` | {badge} | "
                f"`{len(item.blast.impacted_nodes)}` | `{len(item.blast.impacted_files)}` |"
            )
        lines.append("")

        impacted_reviews = [r for r in report.reviewed_files if r.blast.impacted_nodes]
        if impacted_reviews:
            lines.append("<details>")
            lines.append("<summary>💥 Upstream Blast-Radius Call Chains (click to expand)</summary>")
            lines.append("")
            for item in impacted_reviews:
                lines.append(f"#### `{item.file_path}` ({RISK_BADGE.get(item.blast.risk_level, item.blast.risk_level)})")
                for node in item.blast.impacted_nodes[:12]:
                    lines.append(
                        f"- **Hop {node.hop}** (`{node.relation}`): `{node.file_path}:L{node.start_line}` → `{node.name}`"
                    )
                if len(item.blast.impacted_nodes) > 12:
                    lines.append(f"- *...and {len(item.blast.impacted_nodes) - 12} more upstream caller(s)*")
                lines.append("")
            lines.append("</details>")
            lines.append("")
    else:
        lines.append("> ✅ No executable logic files changed against this base ref.")
        lines.append("")

    if report.findings:
        lines.append("### 🐛 Actionable Findings & Suggested Patches")
        lines.append("")
        for idx, bug in enumerate(report.findings, start=1):
            sev_badge = RISK_BADGE.get(bug.severity, bug.severity)
            lines.append(f"#### {idx}. [{sev_badge}] {bug.title}")
            lines.append(f"**Location:** `{bug.file_path}` (`{bug.lines}`) · **Symbol:** `{bug.symbol}`")
            lines.append(f"- **Why:** {bug.explanation}")
            lines.append(f"- **Fix:** {bug.fix}")
            if bug.diff_patch:
                lines.append(f"{FENCE}diff")
                lines.append(bug.diff_patch.strip())
                lines.append(FENCE)
            lines.append("")
    elif report.llm_provider != "none":
        lines.append("### ✅ LLM Bug Audit")
        lines.append("No actionable bugs or security issues were detected in the changed logic files.")
        lines.append("")

    if report.errors:
        lines.append("<details>")
        lines.append("<summary>⚠️ Review Notes / Warnings</summary>")
        lines.append("")
        for err in report.errors:
            lines.append(f"- {err}")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    lines.append("---")
    lines.append("*Generated by **FaultLine** — GraphRAG Code Triage & Blast-Radius Reviewer*")
    return "\n".join(lines) + "\n"


def render_pr_sarif(report: PRReviewReport) -> str:
    return build_sarif_report(report.to_scan_result())