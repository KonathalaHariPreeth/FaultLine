(() => {
  const state = {
    mode: "smart",
    files: [],
    activeFile: null,
    findings: [],
    nnGraph: null,
    eventSource: null,
    activeLines: new Set(),
    isGitRepo: true,
  };

  const $ = (id) => document.getElementById(id);
  const on = (id, evt, fn) => {
    const el = $(id);
    if (el) el.addEventListener(evt, fn);
  };

  function showToast(msg) {
    const el = $("toast");
    if (!el) return;
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function setProgress(step, total) {
    const track = $("progress-track");
    const fill = $("progress-fill");
    if (!track || !fill) return;
    if (!total || step <= 0) {
      track.classList.add("hidden");
      fill.style.width = "0%";
      return;
    }
    track.classList.remove("hidden");
    fill.style.width = `${Math.min(100, Math.round((step / total) * 100))}%`;
  }

  function setStatus(kind, text) {
    const dot = $("status-dot");
    const txt = $("status-text");
    if (dot) dot.className = `status-dot ${kind}`;
    if (txt) txt.textContent = text;

    const bar = $("scan-status");
    if (!bar) return;
    let stopBtn = $("btn-stop-scan");
    if (kind === "running" && state.eventSource) {
      if (!stopBtn) {
        stopBtn = document.createElement("button");
        stopBtn.id = "btn-stop-scan";
        stopBtn.className = "btn btn-xs btn-stop";
        stopBtn.textContent = "Stop";
        stopBtn.addEventListener("click", () => {
          if (state.eventSource) {
            state.eventSource.close();
            state.eventSource = null;
          }
          setProgress(0, 0);
          setStatus("idle", "Audit stopped by user.");
        });
        bar.appendChild(stopBtn);
      }
    } else if (stopBtn) {
      stopBtn.remove();
    }
  }

  async function fetchJson(url, opts) {
    const res = await fetch(url, opts);
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    return data;
  }

  function updateGitControls() {
    const diffBtn = $("btn-scan-diff");
    if (diffBtn) {
      diffBtn.disabled = !state.isGitRepo;
      diffBtn.title = state.isGitRepo
        ? "Audit files modified in Git diff"
        : "Selected folder is not a Git repository (.git not found)";
    }
  }

  async function refreshStatus() {
    const data = await fetchJson("/api/status");
    state.isGitRepo = Boolean(data.is_git_repo);
    updateGitControls();

    if ($("repo-input")) $("repo-input").value = data.repo_path || "";
    if ($("stat-nodes")) $("stat-nodes").textContent = data.nodes;
    if ($("stat-edges")) $("stat-edges").textContent = data.edges;
    if ($("stat-diff")) $("stat-diff").textContent = state.isGitRepo ? data.changed_count : "N/A";

    const sel = $("model-select");
    if (!sel) return;
    const prev = sel.value;
    sel.innerHTML = "";
    const models = data.models || [];
    if (!models.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No Ollama models";
      sel.appendChild(opt);
    } else {
      models.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m;
        opt.textContent = m;
        sel.appendChild(opt);
      });
      if (prev && models.includes(prev)) sel.value = prev;
    }
  }

  async function loadPresets() {
    const sel = $("repo-preset");
    if (!sel) return;
    const data = await fetchJson("/api/repos/presets");
    sel.innerHTML = "";
    const presets = data.presets || [];
    if (!presets.length) {
      const opt = document.createElement("option");
      opt.value = "";
      opt.textContent = "No repos";
      sel.appendChild(opt);
      return;
    }
    presets.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.path;
      opt.textContent = p.label;
      if (data.current && p.path.toLowerCase() === data.current.toLowerCase()) {
        opt.selected = true;
      }
      sel.appendChild(opt);
    });
  }

  async function loadFiles() {
    if (state.mode === "diff" && !state.isGitRepo) {
      state.files = [];
      $("file-list").innerHTML = `<div class="empty-state">Selected folder is not a Git repository (.git not found). Switch to <strong>Top Risk</strong> or <strong>All</strong>.</div>`;
      return;
    }
    const data = await fetchJson(`/api/files?mode=${encodeURIComponent(state.mode)}`);
    state.files = data.files || [];
    renderFileList();
  }

  function renderFileList() {
    const list = $("file-list");
    if (!list) return;
    const query = ($("file-filter")?.value || "").trim().toLowerCase();
    const filtered = state.files.filter((f) => f.file_path.toLowerCase().includes(query));

    if (!filtered.length) {
      list.innerHTML = `<div class="empty-state">No files matched in "${escapeHtml(state.mode)}" mode.</div>`;
      return;
    }

    const maxRisk = Math.max(1, ...filtered.map((f) => f.risk_score || 0));
    list.innerHTML = filtered
      .map((f) => {
        const active = state.activeFile === f.file_path ? "active" : "";
        const pct = Math.min(100, Math.round(((f.risk_score || 0) / maxRisk) * 100));
        return `
          <div class="file-row ${active}" data-path="${escapeHtml(f.file_path)}">
            <div class="file-row-top">
              <span class="file-name" title="${escapeHtml(f.file_path)}">${escapeHtml(f.file_path)}</span>
              <span class="risk-num">${f.risk_score}</span>
            </div>
            <div class="risk-bar-track"><div class="risk-bar-fill" style="width:${pct}%"></div></div>
            <div class="file-row-meta">
              <span>${f.caller_count} callers · ${f.impacted_files} ext</span>
              <span class="badge badge-${escapeHtml(f.blast_risk)}">${escapeHtml(f.blast_risk)}</span>
            </div>
          </div>
        `;
      })
      .join("");

    list.querySelectorAll(".file-row").forEach((row) => {
      row.addEventListener("click", () => selectFile(row.dataset.path));
    });
  }

  function ensureNNGraph() {
    if (state.nnGraph) return state.nnGraph;
    const mount = $("nn-mount");
    if (!mount || typeof window.FaultLineNNGraph !== "function") return null;

    state.nnGraph = new window.FaultLineNNGraph(mount, {
      onSelectNode: (node) => {
        if (node && node.file_path) {
          state.activeFile = node.file_path;
          if ($("active-file-pill")) $("active-file-pill").textContent = node.file_path;
          renderFileList();
          loadSource(node.file_path).catch(() => {});
        }
      },
      onOpenSource: async (node) => {
        if (!node || !node.file_path) return;
        const ln = Number(node.start_line) || 1;
        state.activeFile = node.file_path;
        state.activeLines = new Set([ln]);
        if ($("active-file-pill")) $("active-file-pill").textContent = node.file_path;
        renderFileList();
        switchStageTab("code");
        await loadSource(node.file_path);
        const row = $("code-viewer")?.querySelector(`[data-line="${ln}"]`);
        if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
      },
    });
    return state.nnGraph;
  }

  async function selectFile(filePath, highlightLines = null) {
    state.activeFile = filePath;
    state.activeLines = highlightLines || new Set();
    if ($("active-file-pill")) $("active-file-pill").textContent = filePath;
    renderFileList();
    await Promise.all([loadGraph(filePath), loadSource(filePath)]);
  }

  async function loadGraph(focus = null) {
    const url = focus
      ? `/api/nn-graph?focus=${encodeURIComponent(focus)}&depth=4`
      : "/api/nn-graph";
    const data = await fetchJson(url);
    const graph = ensureNNGraph();
    if (graph) graph.loadData(data);
  }

  async function loadSource(filePath) {
    const data = await fetchJson(`/api/file?path=${encodeURIComponent(filePath)}`);
    const lines = (data.code || "").split(/\r?\n/);
    $("code-viewer").innerHTML = lines
      .map((line, idx) => {
        const ln = idx + 1;
        const hl = state.activeLines.has(ln) ? "highlight" : "";
        return `<div class="code-line ${hl}" data-line="${ln}"><span class="line-no">${ln}</span><span class="line-txt">${escapeHtml(line)}</span></div>`;
      })
      .join("");
  }

  function parseLineSet(linesStr) {
    const nums = (String(linesStr || "").match(/\d+/g) || []).map(Number);
    const set = new Set();
    if (!nums.length) return set;
    const start = nums[0];
    const end = nums.length >= 2 ? Math.max(start, nums[1]) : start;
    for (let i = start; i <= Math.min(end, start + 60); i++) set.add(i);
    return set;
  }

  function formatDiffHtml(diffText) {
    return (diffText || "")
      .split(/\r?\n/)
      .map((line) => {
        if (line.startsWith("+")) return `<div class="diff-add">${escapeHtml(line)}</div>`;
        if (line.startsWith("-")) return `<div class="diff-del">${escapeHtml(line)}</div>`;
        return `<div class="diff-ctx">${escapeHtml(line)}</div>`;
      })
      .join("");
  }

  function isUnifiedDiff(diffText) {
    const lines = String(diffText || "").split(/\r?\n/);
    const hasDel = lines.some((l) => l.startsWith("-") && !l.startsWith("---"));
    const hasAdd = lines.some((l) => l.startsWith("+") && !l.startsWith("+++"));
    return hasDel && hasAdd;
  }

  function renderFindings() {
    const list = $("findings-list");
    if (!list) return;
    if (!state.findings.length) {
      list.innerHTML = `<div class="empty-state">No actionable bugs detected.</div>`;
      return;
    }

    list.innerHTML = state.findings
      .map((b, idx) => {
        const rawPatch = (b.diff_patch || "").trim();
        const validDiff = isUnifiedDiff(rawPatch);
        return `
          <article class="finding-card" data-idx="${idx}">
            <div class="finding-head">
              <div class="finding-title">${escapeHtml(b.title)}</div>
              <span class="badge badge-${escapeHtml(b.severity)}">${escapeHtml(b.severity)}</span>
            </div>
            <div class="finding-loc" data-file="${escapeHtml(b.file_path)}" data-lines="${escapeHtml(b.lines)}">
              ${escapeHtml(b.file_path)} (${escapeHtml(b.lines)}) · ${escapeHtml(b.symbol)}
            </div>
            <div class="finding-body"><strong>Why:</strong> ${escapeHtml(b.explanation)}</div>
            <div class="finding-body"><strong>Fix:</strong> ${escapeHtml(b.fix)}</div>
            ${rawPatch ? `<div class="diff-box">${formatDiffHtml(rawPatch)}</div>` : ""}
            <div class="patch-actions">
              ${
                validDiff
                  ? `<button class="btn btn-xs btn-verify btn-apply-patch" data-idx="${idx}">Apply &amp; Verify (pytest)</button>`
                  : rawPatch
                    ? `<button class="btn btn-xs btn-ghost btn-copy-patch" data-idx="${idx}">Copy Fix Snippet</button>
                       <span style="font-family:var(--font-mono);font-size:9.5px;color:var(--high)">No +/- diff markers</span>`
                    : `<span style="font-family:var(--font-mono);font-size:9.5px;color:var(--text-muted)">No diff patch</span>`
              }
            </div>
            <div class="patch-log hidden" id="patch-log-${idx}"></div>
          </article>
        `;
      })
      .join("");

    list.querySelectorAll(".finding-loc").forEach((el) => {
      el.addEventListener("click", async () => {
        switchStageTab("code");
        await selectFile(el.dataset.file, parseLineSet(el.dataset.lines));
        const firstLine = [...state.activeLines][0];
        if (firstLine) {
          const row = $("code-viewer").querySelector(`[data-line="${firstLine}"]`);
          if (row) row.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    });

    list.querySelectorAll(".btn-apply-patch").forEach((btn) => {
      btn.addEventListener("click", () => applyFindingPatch(Number(btn.dataset.idx), btn));
    });

    list.querySelectorAll(".btn-copy-patch").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const finding = state.findings[Number(btn.dataset.idx)];
        await navigator.clipboard.writeText(finding.diff_patch || "");
        showToast("Copied fix snippet to clipboard.");
      });
    });
  }

  async function applyFindingPatch(idx, btn) {
    const finding = state.findings[idx];
    const log = $(`patch-log-${idx}`);
    btn.disabled = true;
    btn.textContent = "Verifying with pytest...";
    log.className = "patch-log";
    log.textContent = "Applying patch and executing pytest suite...";

    try {
      const res = await fetchJson("/api/patch/apply", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          file_path: finding.file_path,
          diff_patch: finding.diff_patch,
        }),
      });
      log.classList.add(res.verified ? "ok" : "fail");
      log.textContent = `${res.message}\n${res.test_output ? "\n" + res.test_output.slice(-800) : ""}`;
      btn.textContent = res.verified
        ? "Verified & Applied"
        : res.reverted
          ? "Reverted (Tests Failed)"
          : "Patch Didn't Match";
      if (res.verified) {
        showToast("Patch verified by pytest and saved.");
        await refreshStatus();
        if (state.activeFile === finding.file_path) await loadSource(finding.file_path);
      } else {
        btn.disabled = false;
      }
    } catch (err) {
      log.classList.add("fail");
      log.textContent = `Patch error: ${err.message}`;
      btn.disabled = false;
      btn.textContent = "Retry Apply & Verify";
    }
  }

  function startScan(mode) {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    if (mode === "file" && !state.activeFile) {
      showToast("Select a file from the left rail first.");
      return;
    }
    if (mode === "diff" && !state.isGitRepo) {
      showToast("Folder is not a Git repository — use File or Top 5.");
      return;
    }

    const model = $("model-select")?.value || "";
    const useCache = $("chk-cache") ? $("chk-cache").checked : true;
    const useGraph = $("chk-graph") ? $("chk-graph").checked : true;
    const params = new URLSearchParams({
      mode,
      model,
      top: "5",
      use_cache: String(useCache),
      use_graph: String(useGraph),
    });
    if (mode === "file") params.set("target", state.activeFile);

    state.findings = [];
    $("findings-list").innerHTML = `<div class="empty-state">Streaming chunks to local Ollama...</div>`;
    setProgress(1, 100);

    const es = new EventSource(`/api/scan/stream?${params.toString()}`);
    state.eventSource = es;
    setStatus("running", `Starting ${mode} audit (${model || "auto"})...`);

    es.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);
      if (msg.type === "start") {
        setStatus("running", `Auditing with ${msg.model}...`);
      } else if (msg.type === "progress") {
        const tag = msg.cached ? "cache" : "Ollama";
        setProgress(msg.step, msg.total);
        setStatus("running", `[${msg.step}/${msg.total}] ${msg.file_path} (${tag})`);
      } else if (msg.type === "findings") {
        state.findings.push(...(msg.items || []));
        renderFindings();
      } else if (msg.type === "done") {
        state.findings = msg.findings || state.findings;
        renderFindings();
        es.close();
        state.eventSource = null;
        setProgress(0, 0);
        setStatus(
          "done",
          `Done in ${msg.duration_sec}s · ${state.findings.length} finding(s) · ${msg.cache_hits}/${msg.chunks_scanned} cached`
        );
      } else if (msg.type === "error") {
        es.close();
        state.eventSource = null;
        setProgress(0, 0);
        setStatus("error", msg.message);
        $("findings-list").innerHTML = `<div class="error-card">${escapeHtml(msg.message)}</div>`;
      }
    };

    es.onerror = () => {
      es.close();
      state.eventSource = null;
      setProgress(0, 0);
      setStatus("error", "Audit stream disconnected.");
      if (!state.findings.length) {
        $("findings-list").innerHTML = `<div class="error-card">Audit stream disconnected. Confirm Ollama is running and retry.</div>`;
      }
    };
  }

  function downloadFile(filename, content, mime) {
    const blob = new Blob([content], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  }

  function exportMarkdown() {
    if (!state.findings.length) {
      showToast("No findings to export yet.");
      return;
    }
    const md = [
      `# FaultLine Audit Report`,
      ``,
      `Repository: \`${$("repo-input")?.value || "."}\``,
      `Findings: **${state.findings.length}**`,
      ``,
      ...state.findings.map((b, i) => [
        `## ${i + 1}. [${b.severity}] ${b.title}`,
        `- **Location:** \`${b.file_path}\` (${b.lines}) · \`${b.symbol}\``,
        `- **Why:** ${b.explanation}`,
        `- **Fix:** ${b.fix}`,
        b.diff_patch ? `\n\`\`\`diff\n${b.diff_patch}\n\`\`\`\n` : ``,
      ].join("\n")),
    ].join("\n");
    downloadFile("faultline-report.md", md, "text/markdown");
    showToast("Downloaded faultline-report.md");
  }

  function exportSarif() {
    if (!state.findings.length) {
      showToast("No findings to export yet.");
      return;
    }
    const levelMap = { Critical: "error", High: "error", Medium: "warning", Low: "note" };
    const sarif = {
      version: "2.1.0",
      $schema: "https://json.schemastore.org/sarif-2.1.0.json",
      runs: [
        {
          tool: { driver: { name: "FaultLine Studio", version: "0.5.1" } },
          results: state.findings.map((b, i) => {
            const nums = (String(b.lines || "").match(/\d+/g) || []).map(Number);
            return {
              ruleId: `FL${String(i + 1).padStart(3, "0")}`,
              level: levelMap[b.severity] || "warning",
              message: { text: `${b.title}: ${b.explanation} Fix: ${b.fix}` },
              locations: [
                {
                  physicalLocation: {
                    artifactLocation: { uri: b.file_path },
                    region: { startLine: nums[0] || 1 },
                  },
                },
              ],
            };
          }),
        },
      ],
    };
    downloadFile("faultline-report.sarif", JSON.stringify(sarif, null, 2), "application/sarif+json");
    showToast("Downloaded faultline-report.sarif");
  }

  function switchStageTab(tab) {
    $("tab-graph")?.classList.toggle("active", tab === "graph");
    $("tab-code")?.classList.toggle("active", tab === "code");
    $("view-graph")?.classList.toggle("active", tab === "graph");
    $("view-code")?.classList.toggle("active", tab === "code");
    if (tab === "graph" && state.nnGraph) {
      setTimeout(() => state.nnGraph.resize(false), 20);
    }
  }

  async function browseRepo() {
    const btn = $("btn-browse-repo");
    if (!btn) return;
    btn.disabled = true;
    btn.textContent = "...";
    try {
      const res = await fetchJson("/api/repos/browse", { method: "POST" });
      if (!res.cancelled && res.path) {
        $("repo-input").value = res.path;
        await indexRepo();
      }
    } catch (err) {
      showToast(`Browse failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Browse";
    }
  }

  async function indexRepo() {
    const repoPath = ($("repo-input")?.value || "").trim();
    if (!repoPath) return;
    try {
      setStatus("running", "Indexing repository...");
      await fetchJson("/api/repo/load", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo_path: repoPath }),
      });
      state.activeFile = null;
      if ($("active-file-pill")) $("active-file-pill").textContent = "Full repository graph";
      await Promise.all([refreshStatus(), loadPresets(), loadFiles(), loadGraph(null)]);
      setStatus("done", "Repository re-indexed.");
      showToast("Repository indexed.");
    } catch (err) {
      setStatus("error", err.message);
      showToast(err.message);
    }
  }

  async function copyDossier() {
    try {
      const payload = state.activeFile
        ? { mode: "files", files: [state.activeFile] }
        : { mode: state.mode === "diff" ? "diff" : "smart", top: 5 };
      const data = await fetchJson("/api/bundle", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      await navigator.clipboard.writeText(data.markdown);
      showToast(`Copied GraphRAG dossier (${data.files_count} file(s), blast: ${data.overall_blast_risk})`);
    } catch (err) {
      showToast(`Copy failed: ${err.message}`);
    }
  }

  function bindEvents() {
    $("mode-tabs")?.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("mode-tabs").querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.mode = btn.dataset.mode;
        loadFiles();
      });
    });

    on("file-filter", "input", renderFileList);
    on("tab-graph", "click", () => switchStageTab("graph"));
    on("tab-code", "click", () => switchStageTab("code"));

    on("btn-reset-graph", "click", () => {
      state.activeFile = null;
      if ($("active-file-pill")) $("active-file-pill").textContent = "Full repository graph";
      renderFileList();
      loadGraph(null);
    });

    on("btn-load-repo", "click", indexRepo);
    on("btn-browse-repo", "click", browseRepo);
    on("repo-preset", "change", () => {
      const val = $("repo-preset")?.value;
      if (val) {
        $("repo-input").value = val;
        indexRepo();
      }
    });
    on("repo-input", "keydown", (e) => {
      if (e.key === "Enter") indexRepo();
    });

    on("btn-scan-file", "click", () => startScan("file"));
    on("btn-scan-diff", "click", () => startScan("diff"));
    on("btn-scan-smart", "click", () => startScan("smart"));
    on("btn-export-md", "click", exportMarkdown);
    on("btn-export-sarif", "click", exportSarif);
    on("btn-copy-dossier", "click", copyDossier);

    document.addEventListener("keydown", (e) => {
      if (e.key === "/" && document.activeElement.tagName !== "INPUT") {
        e.preventDefault();
        $("file-filter")?.focus();
      } else if (e.key === "Escape") {
        if ($("file-filter")) $("file-filter").value = "";
        renderFileList();
      }
    });
  }

  async function init() {
    bindEvents();
    ensureNNGraph();
    setStatus("running", "Loading workspace...");
    const results = await Promise.allSettled([
      refreshStatus(),
      loadPresets(),
      loadFiles(),
      loadGraph(null),
    ]);
    const failed = results.find((r) => r.status === "rejected");
    if (failed) {
      setStatus("error", `Startup error: ${failed.reason?.message || failed.reason}`);
    } else {
      setStatus("idle", "Idle — local Ollama ready");
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();