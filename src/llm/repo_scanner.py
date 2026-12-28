from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import networkx as nx
import ollama

FENCE = "`" * 3
SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}

SARIF_LEVEL_MAP = {
    "Critical": "error",
    "High": "error",
    "Medium": "warning",
    "Low": "note",
}

SARIF_SECURITY_SCORE_MAP = {
    "Critical": "9.5",
    "High": "7.5",
    "Medium": "5.0",
    "Low": "2.5",
}

FAULTLINE_VERSION = "0.5.0"
FAULTLINE_INFO_URI = "https://github.com/KonathalaHariPreeth/FaultLine"
SARIF_SCHEMA_URI = "https://json.schemastore.org/sarif-2.1.0.json"
PROMPT_CACHE_VERSION = "v3"

CACHE_FILE = Path("ai_cache") / "scan_cache.json"

NON_CODE_EXTENSIONS = {
    ".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".css", ".scss", ".less", ".xml", ".svg", ".csv", ".lock", ".env",
}

TEST_DIR_NAMES = {"tests", "test", "__tests__", "spec", "specs"}

NON_BUG_PHRASES = (
    "no bug found",
    "no real bug",
    "no bugs found",
    "no fix required",
    "no immediate fix",
    "no action required",
    "no changes needed",
    "not a bug",
    "not strictly a bug",
    "not an actual bug",
    "looks correct",
    "logic seems sound",
    "seems logically sound",
)

RISK_PATTERNS = [
    (re.compile(r"\b(eval|exec|subprocess|os\.system|shell\s*=\s*True|innerHTML|dangerouslySetInnerHTML)\b"), 6),
    (re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|DROP)\b", re.IGNORECASE), 4),
    (re.compile(r"\b(except\s*:|catch\s*\(\s*\)|TODO|FIXME|HACK|BUG)\b"), 4),
    (re.compile(r"(?<!/)/(?!/|=|\*)|\b(range|len|index|slice|offset|timeout|retry|lock|mutex|async|await)\b"), 2),
    (re.compile(r"\b(if|elif|else|for|while|switch|case|try|except|catch)\b"), 1),
]

SCAN_SYSTEM_PROMPT = """You are a senior multi-language code auditor performing a strict bug scan.
Analyze ONLY the provided source code, file imports, and cross-file dependency snippets.
Report REAL bugs only: logic errors, wrong units/math, off-by-one errors, null/None crashes,
security vulnerabilities, race conditions, broken edge cases, or mismatched cross-file contracts.
Do NOT report style nitpicks, formatting, missing docstrings, hypothetical issues, or modules already listed under FILE IMPORTS.
If a symbol has no concrete bug, do NOT include it in the array.

Return ONLY a valid JSON array. If there are no real bugs, return [].
Each object in the JSON array MUST have these keys:
- "severity": one of "Critical", "High", "Medium", "Low"
- "symbol": function, method, class, or section name
- "lines": line range string like "L12-L24"
- "title": short 5-10 word bug summary
- "explanation": concise explanation of why it fails and what breaks
- "fix": concrete code fix or exact change needed
- "diff_patch": optional compact unified diff snippet (- old / + new lines), or "" if not applicable
"""


@dataclass
class BugFinding:
    file_path: str
    severity: str
    symbol: str
    lines: str
    title: str
    explanation: str
    fix: str
    diff_patch: str = ""


@dataclass
class RepoScanResult:
    model: str
    files_scanned: int
    chunks_scanned: int
    cache_hits: int
    duration_sec: float
    findings: list[BugFinding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    scan_mode: str = "full"


def _finding_from_dict(item: dict[str, Any]) -> BugFinding:
    """Safely deserialize cached BugFinding dicts across schema versions."""
    return BugFinding(
        file_path=str(item.get("file_path", "")),
        severity=_normalize_severity(str(item.get("severity", "Medium"))),
        symbol=str(item.get("symbol", "")),
        lines=str(item.get("lines", "L1")),
        title=str(item.get("title", "Potential Bug Detected")),
        explanation=str(item.get("explanation", "")),
        fix=str(item.get("fix", "")),
        diff_patch=str(item.get("diff_patch", "") or ""),
    )


def extract_nx_graph(repo_state: Any) -> nx.DiGraph | None:
    if repo_state is None:
        return None
    if isinstance(repo_state, (nx.DiGraph, nx.Graph)):
        return repo_state

    candidates: list[Any] = []
    if isinstance(repo_state, dict):
        for key in ("graph", "knowledge_graph", "kg", "code_graph", "nx_graph"):
            if key in repo_state:
                candidates.append(repo_state[key])
        retriever = repo_state.get("retriever")
        if retriever is not None:
            for attr in ("graph", "knowledge_graph", "kg"):
                if hasattr(retriever, attr):
                    candidates.append(getattr(retriever, attr))
    else:
        for attr in ("graph", "knowledge_graph", "kg"):
            if hasattr(repo_state, attr):
                candidates.append(getattr(repo_state, attr))

    for obj in candidates:
        if isinstance(obj, (nx.DiGraph, nx.Graph)):
            return obj
        if hasattr(obj, "graph") and isinstance(obj.graph, (nx.DiGraph, nx.Graph)):
            return obj.graph
    return None


def extract_repo_root(repo_state: Any) -> Path | None:
    """Locate the indexed repository's root directory on disk, if available."""
    candidates: list[Any] = []
    if isinstance(repo_state, (str, Path)):
        candidates.append(repo_state)
    elif isinstance(repo_state, dict):
        for key in ("repo_path", "path", "repo_root", "root", "directory"):
            if repo_state.get(key):
                candidates.append(repo_state[key])
        parsed = repo_state.get("parsed")
        if parsed is not None and hasattr(parsed, "repo_path"):
            candidates.append(getattr(parsed, "repo_path"))
        retriever = repo_state.get("retriever")
        if retriever is not None:
            for attr in ("repo_path", "repo_root"):
                if hasattr(retriever, attr):
                    candidates.append(getattr(retriever, attr))
    elif repo_state is not None:
        for attr in ("repo_path", "path", "repo_root"):
            if hasattr(repo_state, attr):
                candidates.append(getattr(repo_state, attr))

    for val in candidates:
        try:
            p = Path(str(val)).resolve()
            if p.exists():
                return p if p.is_dir() else p.parent
        except Exception:
            continue
    return None


def _normalize_rel_path(path_str: str) -> str:
    return path_str.replace("\\", "/").lstrip("./").strip()


def _run_git(repo_root: Path, args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except FileNotFoundError:
        return 127, "", "git executable not found in PATH."
    except subprocess.TimeoutExpired:
        return 124, "", "git command timed out."
    except Exception as exc:
        return 1, "", str(exc)


def detect_git_changed_files(
    repo_state: Any,
    repo_root: str | Path | None = None,
    base_ref: str = "HEAD",
    include_untracked: bool = True,
) -> dict[str, Any]:
    """Detect modified/staged/untracked Git files and match them to indexed graph files."""
    root = Path(repo_root).resolve() if repo_root else extract_repo_root(repo_state)
    if root is None:
        return {
            "is_git_repo": False,
            "repo_root": "",
            "base_ref": base_ref,
            "changed_files": [],
            "matched_scannable": [],
            "unmatched_changed": [],
            "error": "Repository path not found in session state.",
        }

    rc, top_out, err = _run_git(root, ["rev-parse", "--show-toplevel"])
    if rc != 0 or not top_out:
        return {
            "is_git_repo": False,
            "repo_root": str(root),
            "base_ref": base_ref,
            "changed_files": [],
            "matched_scannable": [],
            "unmatched_changed": [],
            "error": err or "Indexed folder is not a Git repository.",
        }

    git_root = Path(top_out).resolve()
    changed_set: set[str] = set()

    head_rc, _, _ = _run_git(git_root, ["rev-parse", "--verify", base_ref])
    if head_rc == 0:
        rc_diff, out_diff, err_diff = _run_git(
            git_root, ["diff", "--name-only", "--diff-filter=ACMR", base_ref]
        )
        if rc_diff != 0:
            return {
                "is_git_repo": True,
                "repo_root": str(git_root),
                "base_ref": base_ref,
                "changed_files": [],
                "matched_scannable": [],
                "unmatched_changed": [],
                "error": err_diff or f"Unable to diff against '{base_ref}'.",
            }
        for line in out_diff.splitlines():
            if line.strip():
                changed_set.add(_normalize_rel_path(line))
    else:
        for git_args in (
            ["diff", "--cached", "--name-only", "--diff-filter=ACMR"],
            ["diff", "--name-only", "--diff-filter=ACMR"],
        ):
            _, out_part, _ = _run_git(git_root, git_args)
            for line in out_part.splitlines():
                if line.strip():
                    changed_set.add(_normalize_rel_path(line))

    if include_untracked:
        _, untracked_out, _ = _run_git(git_root, ["ls-files", "--others", "--exclude-standard"])
        for line in untracked_out.splitlines():
            if line.strip():
                changed_set.add(_normalize_rel_path(line))

    rel_prefix = ""
    try:
        sub_rel = root.relative_to(git_root)
        if str(sub_rel) not in ("", "."):
            rel_prefix = _normalize_rel_path(str(sub_rel)) + "/"
    except ValueError:
        rel_prefix = ""

    normalized_changed: list[str] = []
    for rel in sorted(changed_set):
        if rel_prefix:
            if not rel.startswith(rel_prefix):
                continue
            rel = rel[len(rel_prefix) :]
        normalized_changed.append(rel)

    scannable = list_scannable_files(repo_state)
    scannable_lookup = {_normalize_rel_path(f): f for f in scannable}

    matched: list[str] = []
    unmatched: list[str] = []
    for rel in normalized_changed:
        hit = scannable_lookup.get(rel)
        if hit is None:
            for norm_s, orig_s in scannable_lookup.items():
                if norm_s.endswith("/" + rel) or norm_s == rel:
                    hit = orig_s
                    break
        if hit is not None:
            if hit not in matched:
                matched.append(hit)
        else:
            unmatched.append(rel)

    return {
        "is_git_repo": True,
        "repo_root": str(git_root),
        "base_ref": base_ref,
        "changed_files": normalized_changed,
        "matched_scannable": matched,
        "unmatched_changed": unmatched,
        "error": None,
    }


def _get_node_code(attrs: dict[str, Any]) -> str:
    for key in ("code", "source_code", "source", "content"):
        val = attrs.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _group_nodes_by_file(graph: nx.DiGraph) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    by_file: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for nid, attrs in graph.nodes(data=True):
        fpath = attrs.get("file_path") or str(nid).split("::")[0]
        if not fpath:
            continue
        by_file[fpath].append((str(nid), dict(attrs)))

    cleaned: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for fpath, items in sorted(by_file.items()):
        code_symbols = [
            (nid, a)
            for nid, a in items
            if a.get("node_type") in ("function", "method", "class") and _get_node_code(a)
        ]
        if code_symbols:
            code_symbols.sort(key=lambda x: int(x[1].get("start_line", 0)))
            cleaned[fpath] = code_symbols
        else:
            file_nodes = [(nid, a) for nid, a in items if _get_node_code(a)]
            if file_nodes:
                cleaned[fpath] = file_nodes
    return cleaned


def is_test_file(file_path: str) -> bool:
    """Detect unit/integration test files by directory segment or filename convention."""
    p = Path(file_path.replace("\\", "/"))
    if any(part.lower() in TEST_DIR_NAMES for part in p.parts[:-1]):
        return True
    name = p.name.lower()
    if name.startswith("test_") or name.endswith("_test.py"):
        return True
    if any(
        name.endswith(sfx)
        for sfx in (".test.js", ".test.ts", ".test.tsx", ".spec.js", ".spec.ts", ".spec.tsx")
    ):
        return True
    return False


def is_logic_code_file(file_path: str) -> bool:
    p = Path(file_path)
    if p.suffix.lower() in NON_CODE_EXTENSIONS:
        return False
    name_low = p.name.lower()
    if name_low in {"__init__.py", "setup.py", "conftest.py"}:
        return False
    return True


def rank_files_by_risk(repo_state: Any, include_non_code: bool = False) -> list[tuple[str, int]]:
    """Fast local heuristic + graph centrality triage (runs in milliseconds, zero LLM cost)."""
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return []

    grouped = _group_nodes_by_file(graph)
    scored: list[tuple[str, int]] = []

    for fpath, nodes in grouped.items():
        if not include_non_code and not is_logic_code_file(fpath):
            continue

        score = 0
        combined_code = "\n".join(_get_node_code(a) for _, a in nodes)
        if len(combined_code.strip()) < 40:
            continue

        cross_calls = 0
        for nid, _ in nodes:
            if nid in graph:
                for _, target, edata in graph.out_edges(nid, data=True):
                    if edata.get("relation") == "CALLS":
                        t_file = graph.nodes[target].get("file_path", "")
                        if t_file and t_file != fpath:
                            cross_calls += 1
        score += min(cross_calls * 5, 25)

        for pat, weight in RISK_PATTERNS:
            hits = len(pat.findall(combined_code))
            score += min(hits, 12) * weight

        if is_test_file(fpath):
            score = max(1, score // 3)

        scored.append((fpath, score))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def list_scannable_files(repo_state: Any) -> list[str]:
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return []
    return sorted(_group_nodes_by_file(graph).keys())


def _load_cache() -> dict[str, list[dict[str, Any]]]:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, list[dict[str, Any]]]) -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(cache, indent=2), encoding="utf-8")
    except Exception:
        pass


def clear_scan_cache() -> None:
    try:
        if CACHE_FILE.exists():
            CACHE_FILE.unlink()
    except Exception:
        pass


def _truncate_at_line_boundary(
    code: str,
    max_chars: int,
    suffix: str = "\n# ... (remaining lines omitted)",
) -> str:
    """Truncate code strictly at a newline boundary so syntax is never sliced mid-statement."""
    if len(code) <= max_chars:
        return code
    cut = code[:max_chars]
    last_nl = cut.rfind("\n")
    if last_nl > 0:
        cut = cut[:last_nl]
    return cut.rstrip() + suffix


def _extract_file_imports(
    repo_root: Path | None,
    graph: nx.DiGraph,
    file_path: str,
    max_lines: int = 35,
) -> str:
    """Extract top-level import lines so chunked symbols don't trigger false missing-import alerts."""
    raw_text = ""
    if repo_root is not None:
        candidate = repo_root / file_path
        if candidate.is_file():
            try:
                raw_text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                raw_text = ""
    if not raw_text:
        for _, attrs in graph.nodes(data=True):
            if attrs.get("node_type") == "file" and attrs.get("file_path") == file_path:
                raw_text = _get_node_code(attrs)
                break
    if not raw_text:
        return ""

    import_lines: list[str] = []
    in_multiline = False
    for line in raw_text.splitlines()[:120]:
        stripped = line.strip()
        if in_multiline:
            import_lines.append(line)
            if ")" in stripped:
                in_multiline = False
        elif re.match(
            r"^(import\s+|from\s+\S+\s+import\s+|use\s+|#include\s+|const\s+\w+\s*=\s*require\()",
            stripped,
        ):
            import_lines.append(line)
            if "(" in stripped and ")" not in stripped:
                in_multiline = True
        if len(import_lines) >= max_lines:
            break
    return "\n".join(import_lines)


def _collect_cross_file_callees(
    graph: nx.DiGraph,
    file_path: str,
    node_ids: list[str],
    max_callees: int = 3,
) -> str:
    seen: set[str] = set()
    snippets: list[str] = []

    for nid in node_ids:
        if nid not in graph:
            continue
        for _, target, edata in graph.out_edges(nid, data=True):
            if edata.get("relation") != "CALLS" or target in seen:
                continue
            t_attrs = graph.nodes[target]
            t_file = t_attrs.get("file_path", "")
            if not t_file or t_file == file_path:
                continue
            seen.add(target)
            sig = t_attrs.get("signature") or t_attrs.get("name", str(target))
            code_preview = _truncate_at_line_boundary(_get_node_code(t_attrs), 260, suffix="\n# ...")
            snippets.append(
                f"Callee: {target} (L{t_attrs.get('start_line', 1)}-L{t_attrs.get('end_line', 1)})\n"
                f"Signature: {sig}\n{code_preview}"
            )
            if len(snippets) >= max_callees:
                break
        if len(snippets) >= max_callees:
            break

    return "\n\n".join(snippets)


def _chunk_file_nodes(
    nodes: list[tuple[str, dict[str, Any]]],
    max_chars: int = 2600,
) -> list[tuple[list[str], str]]:
    chunks: list[tuple[list[str], str]] = []
    cur_ids: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0

    for nid, attrs in nodes:
        code = _get_node_code(attrs)
        if not code:
            continue
        code = _truncate_at_line_boundary(code, max_chars)
        block = (
            f"### {attrs.get('node_type', 'symbol')}: {attrs.get('name', nid)} "
            f"(L{attrs.get('start_line', 1)}-L{attrs.get('end_line', 1)})\n"
            f"{FENCE}\n{code}\n{FENCE}"
        )
        if cur_parts and (cur_len + len(block) > max_chars):
            chunks.append((cur_ids, "\n\n".join(cur_parts)))
            cur_ids = []
            cur_parts = []
            cur_len = 0
        cur_ids.append(nid)
        cur_parts.append(block)
        cur_len += len(block)

    if cur_parts:
        chunks.append((cur_ids, "\n\n".join(cur_parts)))
    return chunks


def _call_ollama(
    model_name: str,
    user_prompt: str,
    use_thinking: bool = False,
) -> str:
    messages = [
        {"role": "system", "content": SCAN_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    ctx_size = 2048 if len(user_prompt) < 2600 else 3072
    kwargs: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "stream": False,
        "keep_alive": "10m",
        "options": {
            "temperature": 0.1,
            "num_ctx": ctx_size,
            "num_predict": 1100 if use_thinking else 750,
        },
    }

    try:
        resp = ollama.chat(**kwargs, think=use_thinking)
    except (TypeError, ollama.ResponseError):
        resp = ollama.chat(**kwargs)

    msg = resp.get("message") if isinstance(resp, dict) else getattr(resp, "message", None)
    if not msg:
        return ""
    content = msg.get("content", "") if isinstance(msg, dict) else (getattr(msg, "content", "") or "")
    if content.strip():
        return content
    thinking = msg.get("thinking", "") if isinstance(msg, dict) else (getattr(msg, "thinking", "") or "")
    return thinking


def _normalize_severity(raw: str) -> str:
    low = (raw or "").strip().lower()
    if "crit" in low:
        return "Critical"
    if "high" in low:
        return "High"
    if "med" in low:
        return "Medium"
    if "low" in low:
        return "Low"
    return "Medium"


def _is_non_bug_finding(title: str, explanation: str, fix: str) -> bool:
    combined = f"{title} {explanation} {fix}".lower()
    return any(phrase in combined for phrase in NON_BUG_PHRASES)


def _salvage_json_objects(text: str) -> list[dict[str, Any]]:
    """Extract complete JSON objects from a truncated JSON array response."""
    decoder = json.JSONDecoder()
    objs: list[dict[str, Any]] = []
    idx = text.find("[")
    pos = idx + 1 if idx != -1 else 0
    while pos < len(text):
        brace = text.find("{", pos)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            if isinstance(obj, dict):
                objs.append(obj)
            pos = end
        except json.JSONDecodeError:
            pos = brace + 1
    return objs


def _dict_items_to_findings(items: list[Any], file_path: str) -> list[BugFinding]:
    parsed: list[BugFinding] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title", "")).strip()
        explanation = str(item.get("explanation", "")).strip()
        fix = str(item.get("fix", "Inspect and patch the logic.")).strip()
        if not title and not explanation:
            continue
        if _is_non_bug_finding(title, explanation, fix):
            continue
        parsed.append(
            BugFinding(
                file_path=file_path,
                severity=_normalize_severity(str(item.get("severity", "Medium"))),
                symbol=str(item.get("symbol", file_path.split("/")[-1])).strip(),
                lines=str(item.get("lines", "L1")).strip(),
                title=title or "Potential Bug Detected",
                explanation=explanation,
                fix=fix,
                diff_patch=str(item.get("diff_patch", "") or "").strip(),
            )
        )
    return parsed


def _parse_findings(raw_text: str, file_path: str) -> list[BugFinding]:
    text = (raw_text or "").strip()
    if not text or text == "[]":
        return []

    fenced = re.search(rf"{FENCE}(?:json)?\s*(\[[\s\S]*?\])\s*{FENCE}", text)
    json_str = fenced.group(1) if fenced else None
    if json_str is None:
        start = text.find("[")
        end = text.rfind("]")
        if start != -1 and end > start:
            json_str = text[start : end + 1]

    if json_str:
        try:
            data = json.loads(json_str)
            if isinstance(data, list):
                return _dict_items_to_findings(data, file_path)
        except json.JSONDecodeError:
            pass

    # Salvage any complete JSON objects if the LLM hit max tokens mid-array
    salvaged = _salvage_json_objects(text)
    if salvaged:
        return _dict_items_to_findings(salvaged, file_path)

    # Never wrap broken/truncated JSON output as an unstructured bug finding
    stripped_low = text.lstrip().lower()
    if stripped_low.startswith((f"{FENCE}json", "[", "{")):
        return []

    lower = text.lower()
    if any(
        phrase in lower
        for phrase in ("no bugs", "no real bugs", "no issues found", "looks clean", *NON_BUG_PHRASES)
    ):
        return []

    return [
        BugFinding(
            file_path=file_path,
            severity="Medium",
            symbol=file_path.split("/")[-1],
            lines="File-level",
            title="Unstructured LLM Bug Note",
            explanation=text[:900],
            fix="Review the finding details above.",
        )
    ]


def run_full_repo_scan(
    repo_state: Any,
    model_name: str,
    selected_files: list[str] | None = None,
    include_graph_context: bool = True,
    use_thinking: bool = False,
    use_cache: bool = True,
    progress_cb: Callable[[int, int, str, bool], None] | None = None,
    finding_cb: Callable[[list[BugFinding]], None] | None = None,
    scan_mode: str = "full",
) -> RepoScanResult:
    t0 = time.perf_counter()
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return RepoScanResult(
            model=model_name,
            files_scanned=0,
            chunks_scanned=0,
            cache_hits=0,
            duration_sec=0.0,
            errors=["Could not locate the indexed Knowledge Graph in session state."],
            scan_mode=scan_mode,
        )

    repo_root = extract_repo_root(repo_state)
    grouped = _group_nodes_by_file(graph)
    if selected_files is None:
        target_files = list(grouped.keys())
    else:
        target_files = [f for f in selected_files if f in grouped]

    imports_by_file: dict[str, str] = {}
    work_items: list[tuple[str, list[str], str]] = []
    for fpath in target_files:
        imports_by_file[fpath] = _extract_file_imports(repo_root, graph, fpath)
        for node_ids, code_block in _chunk_file_nodes(grouped[fpath]):
            work_items.append((fpath, node_ids, code_block))

    cache = _load_cache() if use_cache else {}
    cache_hits = 0

    findings: list[BugFinding] = []
    errors: list[str] = []
    total_chunks = len(work_items)

    for idx, (fpath, node_ids, code_block) in enumerate(work_items, start=1):
        cross_ctx = (
            _collect_cross_file_callees(graph, fpath, node_ids)
            if include_graph_context
            else ""
        )
        file_imports = imports_by_file.get(fpath, "")
        prompt_parts = [f"FILE TO AUDIT: {fpath}"]
        if file_imports:
            prompt_parts.append(
                f"FILE IMPORTS (already imported at top of file):\n{FENCE}\n{file_imports}\n{FENCE}"
            )
        prompt_parts.append(code_block)
        if cross_ctx:
            prompt_parts.append(f"CROSS-FILE DEPENDENCIES:\n{cross_ctx}")
        prompt = "\n\n".join(prompt_parts)

        cache_key = hashlib.sha256(
            f"{PROMPT_CACHE_VERSION}|{model_name}|think={use_thinking}|{prompt}".encode("utf-8")
        ).hexdigest()

        if use_cache and cache_key in cache:
            cache_hits += 1
            if progress_cb:
                progress_cb(idx, total_chunks, fpath, True)
            chunk_findings = [_finding_from_dict(item) for item in cache[cache_key]]
            findings.extend(chunk_findings)
            if finding_cb and chunk_findings:
                finding_cb(chunk_findings)
            continue

        if progress_cb:
            progress_cb(idx, total_chunks, fpath, False)

        try:
            raw = _call_ollama(model_name=model_name, user_prompt=prompt, use_thinking=use_thinking)
            chunk_findings = _parse_findings(raw, fpath)
            findings.extend(chunk_findings)
            if use_cache:
                cache[cache_key] = [b.__dict__ for b in chunk_findings]
                _save_cache(cache)
            if finding_cb and chunk_findings:
                finding_cb(chunk_findings)
        except Exception as exc:
            errors.append(f"{fpath}: {exc}")

    deduped: list[BugFinding] = []
    seen_keys: set[tuple[str, str, str]] = set()
    for b in findings:
        key = (b.file_path, b.symbol.lower(), b.title.lower())
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(b)

    deduped.sort(key=lambda b: (SEVERITY_ORDER.get(b.severity, 9), b.file_path, b.lines))

    return RepoScanResult(
        model=model_name,
        files_scanned=len(target_files),
        chunks_scanned=total_chunks,
        cache_hits=cache_hits,
        duration_sec=round(time.perf_counter() - t0, 2),
        findings=deduped,
        errors=errors,
        scan_mode=scan_mode,
    )


def run_git_diff_scan(
    repo_state: Any,
    model_name: str,
    base_ref: str = "HEAD",
    include_untracked: bool = True,
    logic_files_only: bool = True,
    include_tests: bool = False,
    include_graph_context: bool = True,
    use_thinking: bool = False,
    use_cache: bool = True,
    progress_cb: Callable[[int, int, str, bool], None] | None = None,
    finding_cb: Callable[[list[BugFinding]], None] | None = None,
) -> RepoScanResult:
    """Audit only Git-modified files while keeping 1-hop cross-file call graph context."""
    diff_info = detect_git_changed_files(
        repo_state,
        base_ref=base_ref,
        include_untracked=include_untracked,
    )
    if diff_info["error"]:
        return RepoScanResult(
            model=model_name,
            files_scanned=0,
            chunks_scanned=0,
            cache_hits=0,
            duration_sec=0.0,
            errors=[diff_info["error"]],
            scan_mode=f"git-diff:{base_ref}",
        )

    targets = diff_info["matched_scannable"]
    if logic_files_only:
        targets = [f for f in targets if is_logic_code_file(f)]
    if not include_tests:
        targets = [f for f in targets if not is_test_file(f)]

    if not targets:
        return RepoScanResult(
            model=model_name,
            files_scanned=0,
            chunks_scanned=0,
            cache_hits=0,
            duration_sec=0.0,
            findings=[],
            errors=[],
            scan_mode=f"git-diff:{base_ref}",
        )

    return run_full_repo_scan(
        repo_state=repo_state,
        model_name=model_name,
        selected_files=targets,
        include_graph_context=include_graph_context,
        use_thinking=use_thinking,
        use_cache=use_cache,
        progress_cb=progress_cb,
        finding_cb=finding_cb,
        scan_mode=f"git-diff:{base_ref}",
    )


def _parse_line_range(lines_str: str) -> tuple[int, int]:
    """Parse 'L12-L24', '12-24', or 'L42' into 1-indexed (start_line, end_line)."""
    nums = [int(n) for n in re.findall(r"\d+", lines_str or "")]
    if not nums:
        return 1, 1
    start = max(1, nums[0])
    end = max(start, nums[1]) if len(nums) >= 2 else start
    return start, end


def _make_rule_id(finding: BugFinding) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", finding.title.lower()).strip("-")[:32] or "bug"
    return f"FAULTLINE-{finding.severity.upper()}-{slug}"


def build_sarif_report(result: RepoScanResult) -> str:
    """Serialize scan findings to SARIF 2.1.0 JSON for GitHub Code Scanning & VS Code."""
    rules_by_id: dict[str, dict[str, Any]] = {}
    sarif_results: list[dict[str, Any]] = []

    for b in result.findings:
        rule_id = _make_rule_id(b)
        level = SARIF_LEVEL_MAP.get(b.severity, "warning")
        sec_score = SARIF_SECURITY_SCORE_MAP.get(b.severity, "5.0")
        start_line, end_line = _parse_line_range(b.lines)
        uri = _normalize_rel_path(b.file_path)

        if rule_id not in rules_by_id:
            rules_by_id[rule_id] = {
                "id": rule_id,
                "name": b.title[:64],
                "shortDescription": {"text": b.title},
                "fullDescription": {"text": b.explanation or b.title},
                "defaultConfiguration": {"level": level},
                "properties": {
                    "tags": ["bug", "faultline", "graphrag", b.severity.lower()],
                    "precision": "medium",
                    "security-severity": sec_score,
                },
            }

        fingerprint = hashlib.sha256(
            f"{uri}|{b.symbol}|{start_line}|{b.title}".encode("utf-8")
        ).hexdigest()[:24]

        message_text = f"[{b.severity}] {b.title} ({b.symbol}): {b.explanation}"
        if b.fix:
            message_text += f"\n\nSuggested Fix: {b.fix}"

        entry: dict[str, Any] = {
            "ruleId": rule_id,
            "level": level,
            "message": {"text": message_text},
            "locations": [
                {
                    "physicalLocation": {
                        "artifactLocation": {"uri": uri},
                        "region": {
                            "startLine": start_line,
                            "endLine": end_line,
                        },
                    }
                }
            ],
            "partialFingerprints": {
                "primaryLocationLineHash": fingerprint,
            },
            "properties": {
                "severity": b.severity,
                "symbol": b.symbol,
                "fix": b.fix,
                "diff_patch": b.diff_patch,
                "model": result.model,
            },
        }
        sarif_results.append(entry)

    sarif_doc = {
        "$schema": SARIF_SCHEMA_URI,
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "FaultLine",
                        "version": FAULTLINE_VERSION,
                        "informationUri": FAULTLINE_INFO_URI,
                        "rules": list(rules_by_id.values()),
                    }
                },
                "invocations": [
                    {
                        "executionSuccessful": len(result.errors) == 0,
                        "properties": {
                            "model": result.model,
                            "scanMode": result.scan_mode,
                            "filesScanned": result.files_scanned,
                            "chunksScanned": result.chunks_scanned,
                            "cacheHits": result.cache_hits,
                            "durationSec": result.duration_sec,
                        },
                    }
                ],
                "results": sarif_results,
            }
        ],
    }
    return json.dumps(sarif_doc, indent=2)


def build_markdown_report(result: RepoScanResult) -> str:
    lines = [
        "# FaultLine Repository Bug Scan Report",
        "",
        f"- **Model:** `{result.model}`",
        f"- **Scan Mode:** `{result.scan_mode}`",
        f"- **Files Scanned:** {result.files_scanned} ({result.chunks_scanned} chunks, {result.cache_hits} cached)",
        f"- **Total Findings:** {len(result.findings)}",
        f"- **Scan Duration:** {result.duration_sec}s",
        "",
        "---",
        "",
    ]
    if not result.findings:
        lines.append("No bugs were detected across the scanned files.")
        return "\n".join(lines)

    for i, b in enumerate(result.findings, start=1):
        lines.extend(
            [
                f"## {i}. [{b.severity}] {b.title}",
                f"- **File:** `{b.file_path}` (`{b.lines}`)",
                f"- **Symbol:** `{b.symbol}`",
                f"- **Why it fails:** {b.explanation}",
                f"- **Suggested Fix:** {b.fix}",
            ]
        )
        if b.diff_patch:
            lines.extend(["", f"{FENCE}diff", b.diff_patch, FENCE])
        lines.append("")
    return "\n".join(lines)