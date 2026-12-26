from __future__ import annotations

from typing import Any

import streamlit as st

from src.llm.generator import list_local_models
from src.llm.repo_scanner import (
    BugFinding,
    RepoScanResult,
    build_markdown_report,
    clear_scan_cache,
    list_scannable_files,
    rank_files_by_risk,
    run_full_repo_scan,
)

SEVERITY_BADGE = {
    "Critical": "🔴 Critical",
    "High": "🟠 High",
    "Medium": "🟡 Medium",
    "Low": "🔵 Low",
}


@st.cache_data(ttl=60, show_spinner=False)
def _cached_ollama_models() -> list[str]:
    return list_local_models()


def render_full_repo_scan_tab(
    repo_state: Any,
    default_model: str | None = None,
) -> None:
    st.subheader("🛡️ Graph-Aware Repository Bug Scan")
    st.caption(
        "Static + Graph risk triage runs in milliseconds so Ollama only audits code that matters—with SHA-256 caching for instant repeat scans."
    )

    if not repo_state:
        st.info("Parse & Index a repository in the sidebar first to run a Bug Scan.")
        return

    all_files = list_scannable_files(repo_state)
    ranked_code = rank_files_by_risk(repo_state, include_non_code=False)
    code_files = [f for f, _ in ranked_code] or all_files
    risk_lookup = dict(ranked_code)

    if not all_files:
        st.warning("No scannable source files were found in the indexed repository.")
        return

    scan_mode = st.radio(
    "Scan Mode",
    options=[
        "⚡ Smart Fast Scan (Top Risky Files)",
        "🛡️ Deep Scan (All Code Files)",
        "🎯 Custom File Selection",
    ],
    index=1,
    horizontal=True,
    key="scan_mode_radio",
)
    col1, col2, col3, col4 = st.columns([2, 1.1, 1.1, 1.0])
    with col1:
        models = _cached_ollama_models() or ([default_model] if default_model else ["qwen3.5:4b"])
        # Prefer faster smaller model if installed and user hasn't picked one
        preferred = next((m for m in models if "e2b" in m or "1.5b" in m or "3b" in m), models[0])
        default_pick = default_model if (default_model and default_model in models) else preferred
        default_idx = models.index(default_pick)
        scan_model = st.selectbox("Audit Model (Ollama)", options=models, index=default_idx, key="scan_model_select")
    with col2:
        include_graph = st.checkbox("Cross-File Context", value=True, key="scan_graph_ctx")
    with col3:
        use_cache = st.checkbox("Use Disk Cache", value=True, key="scan_use_cache")
    with col4:
        scan_think = st.checkbox("Thinking Mode", value=False, key="scan_think_mode")

    if scan_mode == "⚡ Smart Fast Scan (Top Risky Files)":
        max_n = max(1, len(code_files))
        default_n = min(5, max_n)
        top_k = st.slider(
            f"Top Risky Code Files to Audit (auto-ranked from {len(code_files)} logic files)",
            min_value=1,
            max_value=max_n,
            value=default_n,
            key="scan_top_k_slider",
        )
        selected_files = code_files[:top_k]
        preview = ", ".join(f"`{f}` (risk {risk_lookup.get(f, 0)})" for f in selected_files)
        st.caption(f"Selected by local static + graph triage: {preview}")
    elif scan_mode == "🛡️ Deep Scan (All Code Files)":
        selected_files = code_files
        st.caption(f"Will audit all **{len(selected_files)}** code files (skipping docs/configs).")
    else:
        selected_files = st.multiselect(
            f"Files to Scan ({len(all_files)} indexed)",
            options=all_files,
            default=code_files[: min(5, len(code_files))],
            key="scan_selected_files",
        )

    btn_col, clear_col = st.columns([4, 1])
    with btn_col:
        run_clicked = st.button(
            f"🚀 Scan {len(selected_files)} File(s) for Bugs",
            type="primary",
            disabled=not selected_files,
            use_container_width=True,
        )
    with clear_col:
        if st.button("🗑️ Clear Cache", use_container_width=True):
            clear_scan_cache()
            st.toast("Scan cache cleared.")

    if run_clicked:
        progress_bar = st.progress(0.0, text="Starting bug scan...")
        status_box = st.empty()
        live_feed = st.empty()
        live_items: list[str] = []

        def _on_progress(step: int, total: int, fpath: str, from_cache: bool) -> None:
            pct = step / max(1, total)
            tag = "⚡ cached" if from_cache else f"🤖 {scan_model}"
            progress_bar.progress(pct, text=f"Chunk {step}/{total} ({tag}): {fpath}")
            status_box.caption(f"Auditing `{fpath}` ({tag})...")

        def _on_finding(new_bugs: list[BugFinding]) -> None:
            for b in new_bugs:
                badge = SEVERITY_BADGE.get(b.severity, b.severity)
                live_items.append(f"- {badge} **{b.title}** — `{b.file_path}` (`{b.lines}`)")
            live_feed.markdown("**Live Findings (streaming as files finish):**\n" + "\n".join(live_items))

        result = run_full_repo_scan(
            repo_state=repo_state,
            model_name=scan_model,
            selected_files=selected_files,
            include_graph_context=include_graph,
            use_thinking=scan_think,
            use_cache=use_cache,
            progress_cb=_on_progress,
            finding_cb=_on_finding,
        )
        progress_bar.empty()
        status_box.empty()
        live_feed.empty()
        st.session_state["full_scan_result"] = result

    result: RepoScanResult | None = st.session_state.get("full_scan_result")
    if result is None:
        return

    st.divider()
    crit_high = sum(1 for b in result.findings if b.severity in ("Critical", "High"))
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Files Scanned", result.files_scanned)
    m2.metric("Total Bugs", len(result.findings))
    m3.metric("Critical / High", crit_high)
    m4.metric("Cache Hits", f"{result.cache_hits}/{result.chunks_scanned}")
    m5.metric("Scan Time", f"{result.duration_sec}s")

    if result.errors:
        with st.expander(f"⚠️ {len(result.errors)} file error(s) during scan", expanded=False):
            for err in result.errors:
                st.error(err)

    report_md = build_markdown_report(result)
    st.download_button(
        "⬇️ Download Bug Report (.md)",
        data=report_md,
        file_name="full_repo_bug_report.md",
        mime="text/markdown",
    )

    if not result.findings:
        st.success("No real bugs were reported across the scanned files.")
        return

    sev_filter = st.multiselect(
        "Filter by Severity",
        options=["Critical", "High", "Medium", "Low"],
        default=["Critical", "High", "Medium", "Low"],
        key="scan_sev_filter",
    )
    filtered = [b for b in result.findings if b.severity in sev_filter]

    for idx, bug in enumerate(filtered, start=1):
        badge = SEVERITY_BADGE.get(bug.severity, bug.severity)
        header = f"#{idx} {badge} — {bug.title} ({bug.file_path} · {bug.lines})"
        with st.expander(header, expanded=(idx <= 3)):
            st.markdown(f"**Symbol:** `{bug.symbol}` &nbsp;|&nbsp; **File:** `{bug.file_path}` (`{bug.lines}`)")
            st.markdown(f"**Why it fails:** {bug.explanation}")
            st.markdown(f"**Suggested Fix:**\n{bug.fix}")