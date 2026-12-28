from __future__ import annotations

import re
from pathlib import Path
from typing import Any

SUPPORTED_PLATFORMS = ("antigravity", "claude", "opencode", "codex")

AGENTS_START = "<!-- faultline:start -->"
AGENTS_END = "<!-- faultline:end -->"
FILE_MARKER = "<!-- faultline-managed-adapter -->"


def _claude_command_md(base_ref: str) -> str:
    return (
        f"{FILE_MARKER}\n"
        "# FaultLine GraphRAG Code Review\n\n"
        "Run an automated code review using FaultLine's local GraphRAG engine and **your active Claude model**.\n\n"
        "## Steps\n"
        "1. Run the zero-LLM GraphRAG bundler via Bash:\n"
        f"   - If `$ARGUMENTS` is provided, treat it as the base Git ref (e.g., `main` or `HEAD~1`): "
        "`faultline bundle . --mode diff --base-ref $ARGUMENTS --agent-mode`\n"
        f"   - Otherwise run: `faultline bundle . --mode diff --base-ref {base_ref} --agent-mode`\n"
        "   - If no Git diff files are found, fall back to: `faultline bundle . --mode smart --top 5 --agent-mode`\n"
        "2. Analyze the returned GraphRAG dossier (Git diff, file imports, 1-hop callees, and reverse-BFS upstream blast-radius callers).\n"
        "3. Report **only real bugs, crashes, security issues, or breaking caller contracts** with severity, exact line range, root cause, and a unified diff patch.\n"
        "4. If the user asks you to fix a bug, apply and verify the patch using:\n"
        "   `faultline apply-patch . --file <path> --patch-file <diff_file>`\n"
        "   (FaultLine will run `pytest` and automatically revert if any test fails.)\n"
    )


def _antigravity_workflow_md(base_ref: str) -> str:
    return (
        "---\n"
        "description: Run a FaultLine GraphRAG code review using the active Antigravity model\n"
        "---\n"
        f"{FILE_MARKER}\n"
        "# FaultLine GraphRAG Code Review Workflow\n\n"
        "Use your currently selected Antigravity model as the reviewing brain, grounded by FaultLine's deterministic AST + Call-Graph dossier (zero background daemons).\n\n"
        "1. Execute in the workspace terminal:\n"
        f"   `faultline bundle . --mode diff --base-ref {base_ref} --agent-mode`\n"
        "   (If the user specified a branch or ref, pass that to `--base-ref`. If the diff is empty, run `faultline bundle . --mode smart --top 5 --agent-mode`.)\n"
        "2. Read the entire dossier output: focus on the **Git Diff**, **Upstream Blast-Radius Callers**, **Cross-File Callees**, and **File Imports**.\n"
        "3. Produce a crisp automated review:\n"
        "   - Risk & Blast-Radius summary\n"
        "   - Confirmed bugs only (Critical / High / Medium / Low) with exact `file:Lstart-Lend`, why it breaks, and a unified diff patch\n"
        "   - Skip style nitpicks, docstrings, and already-imported modules\n"
        "4. When applying a suggested fix, verify it through `faultline apply-patch . --file <path> --patch-file <diff_file>` so `pytest` validates the change and auto-reverts on failure.\n"
    )


def _opencode_command_md(base_ref: str) -> str:
    return (
        "---\n"
        "description: Run FaultLine GraphRAG diff & blast-radius code review with the active OpenCode model\n"
        "---\n"
        f"{FILE_MARKER}\n"
        "Run FaultLine's zero-LLM GraphRAG bundler to inspect the current changes and perform a strict bug review using your active model.\n\n"
        "1. Run `faultline bundle . --mode diff --base-ref $ARGUMENTS --agent-mode` "
        f"(or `--base-ref {base_ref}` if `$ARGUMENTS` is empty; fall back to `--mode smart --top 5` if no diff files exist).\n"
        "2. Audit the bundled diff, file imports, 1-hop callees, and reverse-BFS blast-radius callers.\n"
        "3. Report confirmed bugs only with severity, line range, impact on upstream callers, and unified diff patches.\n"
        "4. Verify applied patches via `faultline apply-patch . --file <path> --patch-file <diff_file>`.\n"
    )


def _agents_md_block(base_ref: str) -> str:
    return (
        f"{AGENTS_START}\n"
        "## FaultLine GraphRAG Code Review (Native Brain Integration)\n\n"
        "When asked to review code, audit a diff, check blast radius, or run `/faultline`:\n"
        f"1. Run `faultline bundle . --mode diff --base-ref {base_ref} --agent-mode` (zero LLM cost, runs in <1s).\n"
        "   - For a specific file or top risky files: `faultline bundle . --mode files --files <path>` or `faultline bundle . --mode smart --top 5 --agent-mode`.\n"
        "2. Use your currently selected model to audit the returned dossier (diff + imports + 1-hop callees + reverse-BFS blast radius).\n"
        "3. Report real bugs, security flaws, and breaking upstream contracts only—skip style nits.\n"
        "4. To apply and `pytest`-verify a fix safely (with automatic revert on test failure), run:\n"
        "   `faultline apply-patch . --file <path> --patch-file <diff_file>`\n"
        f"{AGENTS_END}"
    )


def _upsert_agents_md(repo_root: Path, base_ref: str) -> Path:
    agents_file = repo_root / "AGENTS.md"
    block = _agents_md_block(base_ref)
    if agents_file.exists():
        existing = agents_file.read_text(encoding="utf-8")
        pattern = re.compile(
            rf"{re.escape(AGENTS_START)}[\s\S]*?{re.escape(AGENTS_END)}",
            flags=re.MULTILINE,
        )
        if pattern.search(existing):
            updated = pattern.sub(block, existing, count=1)
        else:
            sep = "\n\n" if existing.strip() else ""
            updated = existing.rstrip() + sep + block + "\n"
        agents_file.write_text(updated, encoding="utf-8")
    else:
        agents_file.write_text(block + "\n", encoding="utf-8")
    return agents_file


def _remove_agents_md_block(repo_root: Path) -> str | None:
    agents_file = repo_root / "AGENTS.md"
    if not agents_file.exists():
        return None
    existing = agents_file.read_text(encoding="utf-8")
    pattern = re.compile(
        rf"\n*{re.escape(AGENTS_START)}[\s\S]*?{re.escape(AGENTS_END)}\n*",
        flags=re.MULTILINE,
    )
    if not pattern.search(existing):
        return None
    cleaned = pattern.sub("\n\n", existing).strip()
    if cleaned:
        agents_file.write_text(cleaned + "\n", encoding="utf-8")
        return "AGENTS.md (removed FaultLine section)"
    agents_file.unlink()
    return "AGENTS.md (deleted empty file)"


def install_platform_adapters(
    repo_path: str | Path,
    target: str = "all",
    base_ref: str = "HEAD",
) -> dict[str, Any]:
    """Install native zero-daemon slash commands & AGENTS.md instructions."""
    root = Path(repo_path).resolve()
    if not root.exists():
        return {"ok": False, "installed": [], "message": f"Repository path not found: {root}"}

    chosen = list(SUPPORTED_PLATFORMS) if target == "all" else [target]
    installed: list[str] = []
    agents_updated = False

    for plat in chosen:
        if plat == "claude":
            out = root / ".claude" / "commands" / "faultline.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(_claude_command_md(base_ref), encoding="utf-8")
            installed.append(str(out.relative_to(root)).replace("\\", "/"))
        elif plat == "antigravity":
            out = root / ".agent" / "workflows" / "faultline.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(_antigravity_workflow_md(base_ref), encoding="utf-8")
            installed.append(str(out.relative_to(root)).replace("\\", "/"))
            if not agents_updated:
                _upsert_agents_md(root, base_ref)
                installed.append("AGENTS.md")
                agents_updated = True
        elif plat == "opencode":
            out = root / ".opencode" / "commands" / "faultline.md"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(_opencode_command_md(base_ref), encoding="utf-8")
            installed.append(str(out.relative_to(root)).replace("\\", "/"))
        elif plat == "codex":
            if not agents_updated:
                _upsert_agents_md(root, base_ref)
                installed.append("AGENTS.md")
                agents_updated = True

    return {
        "ok": True,
        "installed": installed,
        "message": f"Installed FaultLine native adapters for '{target}': {', '.join(installed)}",
    }


def remove_platform_adapters(repo_path: str | Path, target: str = "all") -> dict[str, Any]:
    """Cleanly remove FaultLine-managed adapter files without touching user content."""
    root = Path(repo_path).resolve()
    chosen = list(SUPPORTED_PLATFORMS) if target == "all" else [target]
    removed: list[str] = []

    file_map = {
        "claude": root / ".claude" / "commands" / "faultline.md",
        "antigravity": root / ".agent" / "workflows" / "faultline.md",
        "opencode": root / ".opencode" / "commands" / "faultline.md",
    }

    for plat in chosen:
        if plat in file_map:
            f = file_map[plat]
            if f.exists() and FILE_MARKER in f.read_text(encoding="utf-8", errors="replace"):
                f.unlink()
                removed.append(str(f.relative_to(root)).replace("\\", "/"))
        if plat in ("antigravity", "codex") or target == "all":
            res = _remove_agents_md_block(root)
            if res and res not in removed:
                removed.append(res)

    if not removed:
        return {"ok": True, "removed": [], "message": "No FaultLine-managed adapters found to remove."}
    return {"ok": True, "removed": removed, "message": f"Removed FaultLine adapters: {', '.join(removed)}"}