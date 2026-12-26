from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass
class PatchResult:
    applied: bool
    verified: bool
    reverted: bool
    file_path: str
    message: str
    test_output: str = ""


def _clean_diff(diff_patch: str) -> list[str]:
    text = (diff_patch or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    return text.splitlines()


def _extract_hunks(diff_lines: list[str]) -> list[tuple[list[str], list[str]]]:
    """Parse unified diff lines into (old_lines, new_lines) replacement blocks."""
    hunks: list[tuple[list[str], list[str]]] = []
    old_block: list[str] = []
    new_block: list[str] = []

    def _flush() -> None:
        nonlocal old_block, new_block
        if old_block or new_block:
            hunks.append((old_block, new_block))
            old_block = []
            new_block = []

    for line in diff_lines:
        if line.startswith(("---", "+++", "diff --git", "index ")):
            continue
        if line.startswith("@@"):
            _flush()
            continue
        if line.startswith("-"):
            old_block.append(line[1:])
        elif line.startswith("+"):
            new_block.append(line[1:])
        elif line.startswith(" "):
            ctx = line[1:]
            old_block.append(ctx)
            new_block.append(ctx)
        else:
            # Bare context line from compact LLM diffs
            if old_block or new_block:
                old_block.append(line)
                new_block.append(line)

    _flush()
    return [(o, n) for o, n in hunks if o]


def _apply_hunks_to_text(original: str, hunks: list[tuple[list[str], list[str]]]) -> tuple[str | None, str]:
    """Apply (old_lines, new_lines) hunks using exact match first, then stripped-line fallback."""
    if not hunks:
        return None, "Diff patch has no removable ('-') lines to match against the file."

    lines = original.splitlines()
    for old_block, new_block in hunks:
        n = len(old_block)
        matched_idx = -1

        # 1. Exact line-sequence match
        for i in range(len(lines) - n + 1):
            if lines[i : i + n] == old_block:
                matched_idx = i
                break

        # 2. Leading/trailing whitespace-tolerant fallback (preserves target indentation)
        if matched_idx == -1:
            norm_old = [l.strip() for l in old_block]
            for i in range(len(lines) - n + 1):
                if [l.strip() for l in lines[i : i + n]] == norm_old:
                    matched_idx = i
                    break

        if matched_idx == -1:
            preview = old_block[0].strip()[:60]
            return None, f"Could not locate target lines in file (first line: '{preview}')."

        # Preserve original indentation if fallback matched with different leading spaces
        orig_indent = re.match(r"^(\s*)", lines[matched_idx]).group(1)
        patch_indent = re.match(r"^(\s*)", old_block[0]).group(1)
        if orig_indent != patch_indent:
            adjusted_new: list[str] = []
            for nl in new_block:
                if nl.startswith(patch_indent):
                    adjusted_new.append(orig_indent + nl[len(patch_indent) :])
                else:
                    adjusted_new.append(orig_indent + nl.lstrip())
            new_block = adjusted_new

        lines = lines[:matched_idx] + new_block + lines[matched_idx + n :]

    trailing_nl = "\n" if original.endswith("\n") else ""
    return "\n".join(lines) + trailing_nl, "OK"


def apply_and_verify_patch(
    repo_root: str | Path,
    file_path: str,
    diff_patch: str,
    test_cmd: list[str] | None = None,
    timeout_sec: int = 60,
    dry_run: bool = False,
) -> PatchResult:
    """Apply a unified diff patch, run tests to verify, and auto-revert on failure."""
    root = Path(repo_root).resolve()
    rel = file_path.replace("\\", "/").lstrip("./")
    target = (root / rel).resolve()

    try:
        target.relative_to(root)
    except ValueError:
        return PatchResult(False, False, False, rel, "Refused: target file is outside repository root.")

    if not target.exists():
        return PatchResult(False, False, False, rel, f"Target file not found: {target}")

    original = target.read_text(encoding="utf-8")
    hunks = _extract_hunks(_clean_diff(diff_patch))
    patched, status = _apply_hunks_to_text(original, hunks)

    if patched is None:
        return PatchResult(False, False, False, rel, status)

    if dry_run:
        return PatchResult(True, False, False, rel, "Dry run succeeded: patch matches cleanly.")

    target.write_text(patched, encoding="utf-8")

    cmd = test_cmd or [sys.executable, "-m", "pytest", "-q"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        if proc.returncode == 0:
            return PatchResult(
                applied=True,
                verified=True,
                reverted=False,
                file_path=rel,
                message="Patch applied and verified — all tests passed.",
                test_output=output,
            )
        # Auto-revert on test failure or missing tests
        target.write_text(original, encoding="utf-8")
        reason = "No tests collected (exit 5)" if proc.returncode == 5 else f"Tests failed (exit {proc.returncode})"
        return PatchResult(
            applied=True,
            verified=False,
            reverted=True,
            file_path=rel,
            message=f"{reason} — automatically reverted {rel}.",
            test_output=output,
        )
    except subprocess.TimeoutExpired:
        target.write_text(original, encoding="utf-8")
        return PatchResult(
            applied=True,
            verified=False,
            reverted=True,
            file_path=rel,
            message=f"Test verification timed out after {timeout_sec}s — automatically reverted {rel}.",
        )
    except Exception as exc:
        target.write_text(original, encoding="utf-8")
        return PatchResult(
            applied=True,
            verified=False,
            reverted=True,
            file_path=rel,
            message=f"Verification error ({exc}) — automatically reverted {rel}.",
        )