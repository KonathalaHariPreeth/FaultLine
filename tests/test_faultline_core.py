from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import networkx as nx
import pytest

import cli
from src.llm import repo_scanner
from src.llm.repo_scanner import (
    BugFinding,
    RepoScanResult,
    _parse_findings,
    build_markdown_report,
    build_sarif_report,
    detect_git_changed_files,
    is_logic_code_file,
    rank_files_by_risk,
    run_full_repo_scan,
)
from src.retrieval.blast_radius import compute_blast_radius, resolve_target_seeds


def _sample_graph() -> nx.DiGraph:
    """Build a small multi-file call graph for deterministic unit tests."""
    g = nx.DiGraph()
    g.add_node(
        "utils/tax.py",
        name="tax.py",
        node_type="file",
        file_path="utils/tax.py",
        start_line=1,
        end_line=12,
        code="def calc_tax(amount, rate):\n    return amount / rate\n",
    )
    g.add_node(
        "utils/tax.py::calc_tax",
        name="calc_tax",
        node_type="function",
        file_path="utils/tax.py",
        start_line=1,
        end_line=6,
        signature="def calc_tax(amount, rate):",
        code="def calc_tax(amount, rate):\n    if rate == 0:\n        pass\n    return amount / rate\n",
    )
    g.add_node(
        "services/checkout.py",
        name="checkout.py",
        node_type="file",
        file_path="services/checkout.py",
        start_line=1,
        end_line=20,
        code="from utils.tax import calc_tax\ndef process_order(total, rate):\n    return calc_tax(total, rate)\n",
    )
    g.add_node(
        "services/checkout.py::process_order",
        name="process_order",
        node_type="function",
        file_path="services/checkout.py",
        start_line=4,
        end_line=12,
        signature="def process_order(total, rate):",
        code="def process_order(total, rate):\n    # TODO validate total\n    return eval('total') + calc_tax(total, rate)\n",
    )
    g.add_node(
        "routes/api.py::checkout_endpoint",
        name="checkout_endpoint",
        node_type="function",
        file_path="routes/api.py",
        start_line=10,
        end_line=18,
        signature="def checkout_endpoint(req):",
        code="def checkout_endpoint(req):\n    return process_order(req['total'], req['rate'])\n",
    )
    g.add_node(
        "README.md",
        name="README.md",
        node_type="file",
        file_path="README.md",
        start_line=1,
        end_line=5,
        code="# Project Documentation\nNothing executable here.\n",
    )

    g.add_edge("utils/tax.py", "utils/tax.py::calc_tax", relation="DEFINES")
    g.add_edge("services/checkout.py", "services/checkout.py::process_order", relation="DEFINES")
    g.add_edge("services/checkout.py", "utils/tax.py", relation="IMPORTS")
    g.add_edge("services/checkout.py::process_order", "utils/tax.py::calc_tax", relation="CALLS")
    g.add_edge("routes/api.py::checkout_endpoint", "services/checkout.py::process_order", relation="CALLS")
    return g


def test_is_logic_code_file_filters_docs_and_configs() -> None:
    assert is_logic_code_file("src/engine.py") is True
    assert is_logic_code_file("web/app.ts") is True
    assert is_logic_code_file("README.md") is False
    assert is_logic_code_file("config.json") is False
    assert is_logic_code_file("src/__init__.py") is False


def test_rank_files_by_risk_prioritizes_dangerous_and_connected_code() -> None:
    graph = _sample_graph()
    ranked = rank_files_by_risk({"graph": graph}, include_non_code=False)
    files = [f for f, _ in ranked]

    assert "README.md" not in files
    assert files[0] == "services/checkout.py"  # has eval + TODO + cross-file CALLS


def test_parse_findings_handles_json_fences_and_clean_responses() -> None:
    raw = """```json
    [
      {
        "severity": "critical",
        "symbol": "calc_tax",
        "lines": "L2-L4",
        "title": "Division by zero on zero rate",
        "explanation": "Passing rate=0 raises ZeroDivisionError.",
        "fix": "Return 0.0 when rate == 0.",
        "diff_patch": "- return amount / rate\\n+ return amount / rate if rate else 0.0"
      }
    ]
    ```"""
    findings = _parse_findings(raw, "utils/tax.py")
    assert len(findings) == 1
    assert findings[0].severity == "Critical"
    assert findings[0].symbol == "calc_tax"
    assert "- return amount / rate" in findings[0].diff_patch

    assert _parse_findings("[]", "utils/tax.py") == []
    assert _parse_findings("No real bugs were found in this file.", "utils/tax.py") == []


def test_sarif_and_markdown_reports_include_patch_and_valid_schema() -> None:
    result = RepoScanResult(
        model="qwen2.5-coder:3b",
        files_scanned=1,
        chunks_scanned=1,
        cache_hits=0,
        duration_sec=0.42,
        scan_mode="git-diff:HEAD",
        findings=[
            BugFinding(
                file_path="utils\\tax.py",
                severity="High",
                symbol="calc_tax",
                lines="L2-L4",
                title="Division by zero",
                explanation="rate can be zero.",
                fix="Guard against zero rate.",
                diff_patch="- return amount / rate\n+ return 0.0 if rate == 0 else amount / rate",
            )
        ],
    )

    md = build_markdown_report(result)
    assert "```diff" in md
    assert "git-diff:HEAD" in md

    sarif = json.loads(build_sarif_report(result))
    assert sarif["version"] == "2.1.0"
    run = sarif["runs"][0]
    assert run["tool"]["driver"]["name"] == "FaultLine"
    assert len(run["results"]) == 1
    loc = run["results"][0]["locations"][0]["physicalLocation"]
    assert loc["artifactLocation"]["uri"] == "utils/tax.py"
    assert loc["region"]["startLine"] == 2
    assert loc["region"]["endLine"] == 4


def test_run_full_repo_scan_uses_sha256_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graph = _sample_graph()
    calls = {"count": 0}

    def fake_ollama(model_name: str, user_prompt: str, use_thinking: bool = False) -> str:
        calls["count"] += 1
        return json.dumps(
            [
                {
                    "severity": "High",
                    "symbol": "calc_tax",
                    "lines": "L1-L4",
                    "title": "Zero division risk",
                    "explanation": "No guard for rate == 0.",
                    "fix": "Check rate == 0 before dividing.",
                    "diff_patch": "",
                }
            ]
        )

    monkeypatch.setattr(repo_scanner, "CACHE_FILE", tmp_path / "scan_cache.json")
    monkeypatch.setattr(repo_scanner, "_call_ollama", fake_ollama)

    first = run_full_repo_scan(
        {"graph": graph},
        model_name="mock-model",
        selected_files=["utils/tax.py"],
        use_cache=True,
    )
    second = run_full_repo_scan(
        {"graph": graph},
        model_name="mock-model",
        selected_files=["utils/tax.py"],
        use_cache=True,
    )

    assert calls["count"] == 1
    assert first.cache_hits == 0
    assert second.cache_hits == 1
    assert len(second.findings) == 1
    assert second.findings[0].title == "Zero division risk"


def test_blast_radius_traces_multi_hop_upstream_callers() -> None:
    graph = _sample_graph()

    seeds = resolve_target_seeds(graph, "calc_tax")
    assert seeds == ["utils/tax.py::calc_tax"]

    report = compute_blast_radius({"graph": graph}, target="calc_tax", max_depth=4)
    assert report.error is None
    impacted_ids = [n.node_id for n in report.impacted_nodes]
    assert "services/checkout.py::process_order" in impacted_ids
    assert "routes/api.py::checkout_endpoint" in impacted_ids
    assert "services/checkout.py" in report.impacted_files
    assert "routes/api.py" in report.impacted_files

    hops = {n.node_id: n.hop for n in report.impacted_nodes}
    assert hops["services/checkout.py::process_order"] == 1
    assert hops["routes/api.py::checkout_endpoint"] == 2


def test_detect_git_changed_files_in_temp_git_repo(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not installed")

    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)

    f = tmp_path / "app_logic.py"
    f.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Modify tracked file so git diff HEAD detects it
    f.write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

    g = nx.DiGraph()
    g.add_node(
        "app_logic.py::add",
        name="add",
        node_type="function",
        file_path="app_logic.py",
        start_line=1,
        end_line=2,
        code="def add(a, b):\n    return a - b\n",
    )

    info = detect_git_changed_files({"repo_path": str(tmp_path), "graph": g}, base_ref="HEAD")
    assert info["is_git_repo"] is True
    assert info["error"] is None
    assert info["matched_scannable"] == ["app_logic.py"]


def test_cli_triage_and_blast_radius_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "math_core.py").write_text(
        "def divide_values(a, b):\n"
        "    if b == 0:\n"
        "        pass\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (tmp_path / "runner.py").write_text(
        "from math_core import divide_values\n\n"
        "def run_job(x, y):\n"
        "    return divide_values(x, y)\n",
        encoding="utf-8",
    )

    rc_triage = cli.main(["triage", str(tmp_path), "--json"])
    assert rc_triage == 0
    triage_data = json.loads(capsys.readouterr().out)
    assert any(item["file_path"].endswith("math_core.py") for item in triage_data)

    rc_br = cli.main(["blast-radius", str(tmp_path), "divide_values", "--json"])
    assert rc_br == 0
    br_data = json.loads(capsys.readouterr().out)
    assert br_data["error"] is None
    assert any(n["name"] == "run_job" for n in br_data["impacted_nodes"])


def test_install_and_uninstall_pre_commit_hook(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not installed")

    from src.git_hook import HOOK_MARKER, install_pre_commit_hook, uninstall_pre_commit_hook

    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)

    # Install cleanly
    res = install_pre_commit_hook(tmp_path, fail_on="Critical")
    assert res["ok"] is True
    hook_file = Path(res["hook_path"])
    assert hook_file.exists()
    content = hook_file.read_text(encoding="utf-8")
    assert HOOK_MARKER in content
    assert "--fail-on Critical" in content

    # Uninstall cleanly
    rem = uninstall_pre_commit_hook(tmp_path)
    assert rem["ok"] is True
    assert not hook_file.exists()

    # Refuse to overwrite a custom hook without --force
    hook_file.write_text("#!/bin/sh\necho custom\n", encoding="utf-8")
    blocked = install_pre_commit_hook(tmp_path, force=False)
    assert blocked["ok"] is False
    forced = install_pre_commit_hook(tmp_path, force=True)
    assert forced["ok"] is True


def test_auto_patcher_applies_on_pass_and_reverts_on_failure(tmp_path: Path) -> None:
    from src.llm.auto_patcher import apply_and_verify_patch

    src_file = tmp_path / "calc.py"
    original = "def safe_div(a, b):\n    return a / b\n"
    src_file.write_text(original, encoding="utf-8")

    (tmp_path / "test_calc.py").write_text(
        "from calc import safe_div\n\n"
        "def test_zero():\n"
        "    assert safe_div(10, 0) == 0.0\n",
        encoding="utf-8",
    )

    # 1. Good patch -> tests pass, patch kept
    good_diff = "-    return a / b\n+    return 0.0 if b == 0 else a / b"
    ok = apply_and_verify_patch(tmp_path, "calc.py", good_diff)
    assert ok.applied is True
    assert ok.verified is True
    assert ok.reverted is False
    assert "if b == 0" in src_file.read_text(encoding="utf-8")

    # 2. Bad patch -> tests fail, file auto-reverted to previous state
    before_bad = src_file.read_text(encoding="utf-8")
    bad_diff = "-    return 0.0 if b == 0 else a / b\n+    return -1.0"
    fail = apply_and_verify_patch(tmp_path, "calc.py", bad_diff)
    assert fail.applied is True
    assert fail.verified is False
    assert fail.reverted is True
    assert src_file.read_text(encoding="utf-8") == before_bad


def test_mcp_tool_helpers_triage_and_blast_radius(tmp_path: Path) -> None:
    from mcp_server import tool_blast_radius, tool_triage_repo

    (tmp_path / "core.py").write_text(
        "def compute_ratio(a, b):\n    return a / b\n",
        encoding="utf-8",
    )
    (tmp_path / "caller.py").write_text(
        "from core import compute_ratio\n\n"
        "def run(x, y):\n    return compute_ratio(x, y)\n",
        encoding="utf-8",
    )

    triage = tool_triage_repo(str(tmp_path), top=5)
    assert triage["total_ranked"] >= 1
    assert any(item["file_path"].endswith("core.py") for item in triage["top_risky_files"])

    br = tool_blast_radius(str(tmp_path), target="compute_ratio", max_depth=3)
    assert br["error"] is None
    assert any(n["name"] == "run" for n in br["impacted_nodes"])


def test_pr_review_generates_markdown_comment_and_sarif(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not installed")

    from src.pr_reviewer import PR_COMMENT_MARKER

    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)

    (tmp_path / "billing.py").write_text(
        "def calc_fee(amount, pct):\n    return amount * pct\n",
        encoding="utf-8",
    )
    (tmp_path / "checkout.py").write_text(
        "from billing import calc_fee\n\n"
        "def charge(amount):\n    return calc_fee(amount, 0.05)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Create a feature branch and modify billing.py
    subprocess.run(["git", "checkout", "-b", "feat/update-fee"], cwd=tmp_path, check=True, capture_output=True)
    (tmp_path / "billing.py").write_text(
        "def calc_fee(amount, pct):\n    return amount / pct\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "billing.py"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "change fee formula"], cwd=tmp_path, check=True, capture_output=True)

    out_md = tmp_path / "pr_comment.md"
    out_sarif = tmp_path / "pr_review.sarif"
    rc = cli.main(
        [
            "pr-review",
            str(tmp_path),
            "--base-ref",
            "main",
            "--out",
            str(out_md),
            "--sarif",
            str(out_sarif),
        ]
    )
    assert rc == 0
    md_text = out_md.read_text(encoding="utf-8")
    assert PR_COMMENT_MARKER in md_text
    assert "billing.py" in md_text
    assert "charge" in md_text

    sarif_data = json.loads(out_sarif.read_text(encoding="utf-8"))
    assert sarif_data["version"] == "2.1.0"
def test_context_bundler_builds_diff_dossier_with_blast_radius(tmp_path: Path) -> None:
    if shutil.which("git") is None:
        pytest.skip("git executable not installed")

    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=tmp_path, check=True)

    (tmp_path / "pricing.py").write_text(
        "import math\n\ndef apply_discount(total, pct):\n    return total * (1 - pct)\n",
        encoding="utf-8",
    )
    (tmp_path / "orders.py").write_text(
        "from pricing import apply_discount\n\ndef finalize(total):\n    return apply_discount(total, 0.1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=tmp_path, check=True, capture_output=True)

    # Modify pricing.py in working tree
    (tmp_path / "pricing.py").write_text(
        "import math\n\ndef apply_discount(total, pct):\n    return total / pct\n",
        encoding="utf-8",
    )

    out_md = tmp_path / "dossier.md"
    rc = cli.main(
        ["bundle", str(tmp_path), "--mode", "diff", "--base-ref", "HEAD", "--agent-mode", "--out", str(out_md)]
    )
    assert rc == 0
    md = out_md.read_text(encoding="utf-8")
    assert "FaultLine GraphRAG Code Review Dossier" in md
    assert "pricing.py" in md
    assert "finalize" in md
    assert "import math" in md
    assert "return total / pct" in md
    assert "faultline apply-patch" in md


def test_platform_setup_installs_and_removes_native_adapters(tmp_path: Path) -> None:
    # Seed existing user content in AGENTS.md to verify non-destructive upsert
    agents = tmp_path / "AGENTS.md"
    agents.write_text("# My Custom Project Rules\nKeep functions pure.\n", encoding="utf-8")

    rc = cli.main(["setup", "all", str(tmp_path), "--base-ref", "main"])
    assert rc == 0
    assert (tmp_path / ".claude" / "commands" / "faultline.md").exists()
    assert (tmp_path / ".agent" / "workflows" / "faultline.md").exists()
    assert (tmp_path / ".opencode" / "commands" / "faultline.md").exists()

    agents_text = agents.read_text(encoding="utf-8")
    assert "Keep functions pure." in agents_text
    assert "faultline bundle . --mode diff --base-ref main" in agents_text

    rc_rm = cli.main(["setup", "all", str(tmp_path), "--remove"])
    assert rc_rm == 0
    assert not (tmp_path / ".claude" / "commands" / "faultline.md").exists()
    assert not (tmp_path / ".agent" / "workflows" / "faultline.md").exists()
    assert not (tmp_path / ".opencode" / "commands" / "faultline.md").exists()
    assert "Keep functions pure." in agents.read_text(encoding="utf-8")
    assert "faultline:start" not in agents.read_text(encoding="utf-8")


def test_cli_apply_patch_verifies_and_reverts(tmp_path: Path) -> None:
    (tmp_path / "math_ops.py").write_text("def inv(x):\n    return 1 / x\n", encoding="utf-8")
    (tmp_path / "test_math_ops.py").write_text(
        "from math_ops import inv\n\ndef test_zero():\n    assert inv(0) == 0.0\n",
        encoding="utf-8",
    )

    good_patch = tmp_path / "good.diff"
    good_patch.write_text("-    return 1 / x\n+    return 0.0 if x == 0 else 1 / x\n", encoding="utf-8")
    assert cli.main(["apply-patch", str(tmp_path), "--file", "math_ops.py", "--patch-file", str(good_patch)]) == 0

    bad_patch = tmp_path / "bad.diff"
    bad_patch.write_text("-    return 0.0 if x == 0 else 1 / x\n+    return 999.0\n", encoding="utf-8")
    assert cli.main(["apply-patch", str(tmp_path), "--file", "math_ops.py", "--patch-file", str(bad_patch)]) == 1
    assert "if x == 0" in (tmp_path / "math_ops.py").read_text(encoding="utf-8")

def test_studio_api_status_files_graph_and_bundle(tmp_path: Path) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    from src.studio_server import create_app

    (tmp_path / "calc.py").write_text(
        "def divide(a, b):\n    return a / b\n",
        encoding="utf-8",
    )
    (tmp_path / "runner.py").write_text(
        "from calc import divide\n\ndef run_all(x):\n    return divide(x, 0)\n",
        encoding="utf-8",
    )

    client = fastapi_testclient.TestClient(create_app(tmp_path))

    st = client.get("/api/status")
    assert st.status_code == 200
    assert st.json()["nodes"] >= 2

    fl = client.get("/api/files?mode=all")
    assert fl.status_code == 200
    paths = [item["file_path"] for item in fl.json()["files"]]
    assert "calc.py" in paths

    gr = client.get("/api/graph?focus=calc.py")
    assert gr.status_code == 200
    assert gr.json()["blast"]["query"] == "calc.py"

    bd = client.post("/api/bundle", json={"mode": "files", "files": ["calc.py"]})
    assert bd.status_code == 200
    assert "calc.py" in bd.json()["markdown"]

def test_studio_api_nn_graph_ask_and_benchmark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fastapi_testclient = pytest.importorskip("fastapi.testclient")
    import src.studio_server as studio_mod
    from src.evaluation.benchmark import BenchmarkSummary, CaseMetrics
    from src.retrieval.hybrid_retriever import RetrievalResult

    (tmp_path / "calc.py").write_text(
        "def divide(a, b):\n    return a / b\n",
        encoding="utf-8",
    )
    (tmp_path / "runner.py").write_text(
        "from calc import divide\n\ndef run_all(x):\n    return divide(x, 0)\n",
        encoding="utf-8",
    )

    app = studio_mod.create_app(tmp_path)
    client = fastapi_testclient.TestClient(app)

    # 1. /api/nn-graph (full + focused blast radius)
    nn_full = client.get("/api/nn-graph")
    assert nn_full.status_code == 200
    full_data = nn_full.json()
    assert full_data["mode"] == "repo"
    assert len(full_data["nodes"]) >= 2

    nn_focus = client.get("/api/nn-graph?focus=calc.py")
    assert nn_focus.status_code == 200
    focus_data = nn_focus.json()
    assert focus_data["blast_mode"] is True
    assert focus_data["initial_blast_id"] is not None

    # 2. /api/ask (mocked retriever, verifies Query-Mode 4-layer neural graph payload)
    seed_id = full_data["nodes"][0]["id"]

    class _DummyRetriever:
        def __init__(self, graph):
            self.knowledge_graph = type("KG", (), {"graph": graph})()

        def retrieve(self, query: str, **kwargs):
            return RetrievalResult(
                query=query,
                mode="graphrag",
                seed_ids=[seed_id],
                expanded_ids=[],
                contexts=[
                    {
                        "node_id": seed_id,
                        "name": "divide",
                        "node_type": "function",
                        "file_path": "calc.py",
                        "start_line": 1,
                        "end_line": 2,
                        "hop": 0,
                        "via_relation": "SEED",
                        "vector_score": 0.91,
                        "rerank_score": 0.96,
                    }
                ],
                stats={"seed_count": 1},
            )

    from cli import load_repo_state
    from src.llm.repo_scanner import extract_nx_graph

    g = extract_nx_graph(load_repo_state(tmp_path))
    monkeypatch.setattr(studio_mod.StudioState, "get_retriever", lambda self: _DummyRetriever(g))

    ask_resp = client.post("/api/ask", json={"query": "How does divide fail?", "use_llm": False})
    assert ask_resp.status_code == 200
    ask_json = ask_resp.json()
    assert ask_json["nn_graph"]["mode"] == "query"
    node_ids = {n["id"] for n in ask_json["nn_graph"]["nodes"]}
    assert "__QUERY__" in node_ids
    assert "__OUTPUT__" in node_ids
    assert len(ask_json["contexts"]) == 1

    # 3. /api/benchmark (mocked benchmark runner)
    dummy_summary = BenchmarkSummary(
        repo_path=str(tmp_path),
        top_n=5,
        hops=2,
        num_cases=1,
        vector_avg_recall=0.5,
        graphrag_avg_recall=1.0,
        vector_root_hit_rate=0.0,
        graphrag_root_hit_rate=1.0,
        vector_avg_mrr=0.0,
        graphrag_avg_mrr=1.0,
        vector_avg_latency_ms=10.0,
        graphrag_avg_latency_ms=25.0,
        cases=[
            CaseMetrics(
                case_id="C1",
                title="Division by zero propagation",
                root_cause_id=seed_id,
                vector_recall=0.5,
                graphrag_recall=1.0,
                vector_root_hit=False,
                graphrag_root_hit=True,
                vector_root_rank=None,
                graphrag_root_rank=1,
                vector_mrr=0.0,
                graphrag_mrr=1.0,
                vector_latency_ms=10.0,
                graphrag_latency_ms=25.0,
            )
        ],
    )
    import src.evaluation.benchmark as bench_mod

    monkeypatch.setattr(studio_mod.StudioState, "get_benchmark_retriever", lambda self: _DummyRetriever(g))
    monkeypatch.setattr(bench_mod, "run_benchmark", lambda **kwargs: dummy_summary)

    bench_resp = client.post("/api/benchmark", json={"top_n": 5, "hops": 2})
    assert bench_resp.status_code == 200
    assert bench_resp.json()["graphrag_root_hit_rate"] == 1.0
