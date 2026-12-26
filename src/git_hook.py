from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

HOOK_MARKER = "# FAULTLINE-MANAGED-PRE-COMMIT-HOOK"


def _resolve_hook_path(repo_path: str | Path) -> tuple[Path | None, str | None]:
    root = Path(repo_path).resolve()
    if not root.exists():
        return None, f"Repository path does not exist: {root}"

    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--git-path", "hooks/pre-commit"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
    except FileNotFoundError:
        return None, "git executable not found in PATH."
    except Exception as exc:
        return None, str(exc)

    if proc.returncode != 0 or not proc.stdout.strip():
        return None, proc.stderr.strip() or "Target directory is not a Git repository."

    hook_rel = Path(proc.stdout.strip())
    hook_path = hook_rel if hook_rel.is_absolute() else (root / hook_rel).resolve()
    return hook_path, None


def _build_hook_script(
    python_exe: str,
    fail_on: str = "High",
    model: str | None = None,
    include_untracked: bool = False,
) -> str:
    py_posix = python_exe.replace("\\", "/")
    cmd_parts = [
        f'"{py_posix}"',
        "-m",
        "cli",
        "scan",
        ".",
        "--mode",
        "diff",
        "--base-ref",
        "HEAD",
        "--fail-on",
        fail_on,
    ]
    if not include_untracked:
        cmd_parts.append("--no-untracked")
    if model:
        cmd_parts.extend(["--model", f'"{model}"'])

    cmd_line = " ".join(cmd_parts)
    return (
        "#!/bin/sh\n"
        f"{HOOK_MARKER}\n"
        "# Installed by FaultLine. Bypass once with: git commit --no-verify\n"
        "echo '[FaultLine] Running pre-commit Git Diff bug scan...'\n"
        f"{cmd_line}\n"
        "STATUS=$?\n"
        "if [ $STATUS -eq 2 ]; then\n"
        f"  echo '[FaultLine] Commit blocked: findings at or above {fail_on} severity.'\n"
        "  echo '[FaultLine] Fix the issues above or bypass once with: git commit --no-verify'\n"
        "  exit 1\n"
        "fi\n"
        "exit $STATUS\n"
    )


def install_pre_commit_hook(
    repo_path: str | Path = ".",
    fail_on: str = "High",
    model: str | None = None,
    include_untracked: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Install a FaultLine pre-commit hook into the target Git repository."""
    hook_path, err = _resolve_hook_path(repo_path)
    if err or hook_path is None:
        return {"ok": False, "hook_path": "", "message": err or "Could not resolve Git hook path."}

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER not in existing and not force:
            return {
                "ok": False,
                "hook_path": str(hook_path),
                "message": (
                    f"Existing custom pre-commit hook found at {hook_path}. "
                    "Re-run with --force to overwrite."
                ),
            }

    hook_path.parent.mkdir(parents=True, exist_ok=True)
    script = _build_hook_script(
        python_exe=sys.executable,
        fail_on=fail_on,
        model=model,
        include_untracked=include_untracked,
    )
    # Write with LF line endings so Git Bash / POSIX /bin/sh never hits \r errors
    with hook_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(script)

    try:
        mode = hook_path.stat().st_mode
        hook_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass

    return {
        "ok": True,
        "hook_path": str(hook_path),
        "message": f"Installed FaultLine pre-commit hook at {hook_path} (gate: --fail-on {fail_on}).",
    }


def uninstall_pre_commit_hook(
    repo_path: str | Path = ".",
    force: bool = False,
) -> dict[str, Any]:
    """Remove a FaultLine-managed pre-commit hook from the target Git repository."""
    hook_path, err = _resolve_hook_path(repo_path)
    if err or hook_path is None:
        return {"ok": False, "hook_path": "", "message": err or "Could not resolve Git hook path."}

    if not hook_path.exists():
        return {"ok": True, "hook_path": str(hook_path), "message": "No pre-commit hook is currently installed."}

    existing = hook_path.read_text(encoding="utf-8", errors="replace")
    if HOOK_MARKER not in existing and not force:
        return {
            "ok": False,
            "hook_path": str(hook_path),
            "message": (
                f"Pre-commit hook at {hook_path} was not created by FaultLine. "
                "Re-run with --force to remove it anyway."
            ),
        }

    hook_path.unlink()
    return {"ok": True, "hook_path": str(hook_path), "message": f"Removed FaultLine pre-commit hook at {hook_path}."}