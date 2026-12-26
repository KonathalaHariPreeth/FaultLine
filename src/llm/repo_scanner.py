from __future__ import annotations

import hashlib
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import networkx as nx
import ollama

SEVERITY_ORDER = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}

CACHE_FILE = Path("ai_cache") / "scan_cache.json"

NON_CODE_EXTENSIONS = {
    ".md", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".css", ".scss", ".less", ".xml", ".svg", ".csv", ".lock", ".env",
}

RISK_PATTERNS = [
    (re.compile(r"\b(eval|exec|subprocess|os\.system|shell\s*=\s*True|innerHTML|dangerouslySetInnerHTML)\b"), 6),
    (re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE|DROP)\b", re.IGNORECASE), 4),
    (re.compile(r"\b(except\s*:|catch\s*\(\s*\)|TODO|FIXME|HACK|BUG)\b"), 4),
    (re.compile(r"(?<!/)/(?!/|=|\*)|\b(range|len|index|slice|offset|timeout|retry|lock|mutex|async|await)\b"), 2),
    (re.compile(r"\b(if|elif|else|for|while|switch|case|try|except|catch)\b"), 1),
]

SCAN_SYSTEM_PROMPT = """You are a senior multi-language code auditor performing a strict bug scan.
Analyze ONLY the provided source code and cross-file dependency snippets.
Report REAL bugs only: logic errors, wrong units/math, off-by-one errors, null/None crashes,
security vulnerabilities, race conditions, broken edge cases, or mismatched cross-file contracts.
Do NOT report style nitpicks, formatting, missing docstrings, or speculative issues.

Return ONLY a valid JSON array. If there are no real bugs, return [].
Each object in the JSON array MUST have these exact keys:
- "severity": one of "Critical", "High", "Medium", "Low"
- "symbol": function, method, class, or section name
- "lines": line range string like "L12-L24"
- "title": short 5-10 word bug summary
- "explanation": concise explanation of why it fails and what breaks
- "fix": concrete code fix or exact change needed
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


@dataclass
class RepoScanResult:
    model: str
    files_scanned: int
    chunks_scanned: int
    cache_hits: int
    duration_sec: float
    findings: list[BugFinding] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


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

        # 1. Cross-file CALLS connectivity from NetworkX
        cross_calls = 0
        for nid, _ in nodes:
            if nid in graph:
                for _, target, edata in graph.out_edges(nid, data=True):
                    if edata.get("relation") == "CALLS":
                        t_file = graph.nodes[target].get("file_path", "")
                        if t_file and t_file != fpath:
                            cross_calls += 1
        score += min(cross_calls * 5, 25)

        # 2. Bug-prone code patterns & logic density
        for pat, weight in RISK_PATTERNS:
            hits = len(pat.findall(combined_code))
            score += min(hits, 12) * weight

        # Slightly de-prioritize test files unless explicitly chosen
        low_path = fpath.lower()
        if "test_" in low_path or "/tests/" in low_path or "\\tests\\" in low_path:
            score = max(1, score // 3)

        scored.append((fpath, score))

    scored.sort(key=lambda item: (-item[1], item[0]))
    return scored


def list_scannable_files(repo_state: Any) -> list[str]:
    graph = extract_nx_graph(repo_state)
    if graph is None:
        return []
    return sorted(_group_nodes_by_file(graph).keys())


def _load_cache() -> dict[str, list[dict[str, str]]]:
    if not CACHE_FILE.exists():
        return {}
    try:
        data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict[str, list[dict[str, str]]]) -> None:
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
            code_preview = _get_node_code(t_attrs)
            if len(code_preview) > 220:
                code_preview = code_preview[:220] + "\n# ..."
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
    max_chars: int = 2200,
) -> list[tuple[list[str], str]]:
    chunks: list[tuple[list[str], str]] = []
    cur_ids: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0

    for nid, attrs in nodes:
        code = _get_node_code(attrs)
        if not code:
            continue
        if len(code) > max_chars:
            code = code[:max_chars] + "\n# ... truncated ..."
        block = (
            f"### {attrs.get('node_type', 'symbol')}: {attrs.get('name', nid)} "
            f"(L{attrs.get('start_line', 1)}-L{attrs.get('end_line', 1)})\n"
            f"```\n{code}\n```"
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
    # Keep context tight (2048/3072) so 4B models stay inside 4GB VRAM with zero CPU spillover
    ctx_size = 2048 if len(user_prompt) < 2800 else 3072
    kwargs: dict[str, Any] = {
        "model": model_name,
        "messages": messages,
        "stream": False,
        "keep_alive": "10m",
        "options": {
            "temperature": 0.1,
            "num_ctx": ctx_size,
            "num_predict": 850 if use_thinking else 500,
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


def _parse_findings(raw_text: str, file_path: str) -> list[BugFinding]:
    text = (raw_text or "").strip()
    if not text or text == "[]":
        return []

    fenced = re.search(r"```(?:json)?\s*(\[[\s\S]*?\])\s*```", text)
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
                parsed: list[BugFinding] = []
                for item in data:
                    if not isinstance(item, dict):
                        continue
                    title = str(item.get("title", "")).strip()
                    explanation = str(item.get("explanation", "")).strip()
                    if not title and not explanation:
                        continue
                    parsed.append(
                        BugFinding(
                            file_path=file_path,
                            severity=_normalize_severity(str(item.get("severity", "Medium"))),
                            symbol=str(item.get("symbol", file_path.split("/")[-1])).strip(),
                            lines=str(item.get("lines", "L1")).strip(),
                            title=title or "Potential Bug Detected",
                            explanation=explanation,
                            fix=str(item.get("fix", "Inspect and patch the logic.")).strip(),
                        )
                    )
                return parsed
        except json.JSONDecodeError:
            pass

    lower = text.lower()
    if any(phrase in lower for phrase in ("no bugs", "no real bugs", "no issues found", "looks clean")):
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
        )

    grouped = _group_nodes_by_file(graph)
    target_files = [f for f in (selected_files or list(grouped.keys())) if f in grouped]

    work_items: list[tuple[str, list[str], str]] = []
    for fpath in target_files:
        for node_ids, code_block in _chunk_file_nodes(grouped[fpath]):
            work_items.append((fpath, node_ids, code_block))

    cache = _load_cache() if use_cache else {}
    cache_dirty = False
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
        prompt = f"FILE TO AUDIT: {fpath}\n\n{code_block}"
        if cross_ctx:
            prompt += f"\n\nCROSS-FILE DEPENDENCIES:\n{cross_ctx}"

        cache_key = hashlib.sha256(
            f"{model_name}|think={use_thinking}|{prompt}".encode("utf-8")
        ).hexdigest()

        if use_cache and cache_key in cache:
            cache_hits += 1
            if progress_cb:
                progress_cb(idx, total_chunks, fpath, True)
            chunk_findings = [BugFinding(**item) for item in cache[cache_key]]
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

    if cache_dirty:
        _save_cache(cache)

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
    )


def build_markdown_report(result: RepoScanResult) -> str:
    lines = [
        "# Full Repository Bug Scan Report",
        "",
        f"- **Model:** `{result.model}`",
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
                "",
            ]
        )
    return "\n".join(lines)