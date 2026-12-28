# FaultLine Quick Start

## 1. Prerequisites

* **Python 3.11+** and **Git** available on `PATH`.
* **Ollama** installed locally ([ollama.com](https://ollama.com)) for LLM auditing and **Ask GraphRAG** synthesis.
  * *Note:* Static triage, Neural Graph, Blast Radius, and Context Dossiers run completely offline with **zero LLM required**.

---

## 2. Clone & Install

### Windows (PowerShell)
```powershell
git clone [https://github.com/](https://github.com/)<your-username>/FaultLine.git
cd FaultLine

python -m venv .venv
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
& .\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
pip install -e .
```

### macOS / Linux
```bash
git clone [https://github.com/](https://github.com/)<your-username>/FaultLine.git
cd FaultLine

python3 -m venv .venv
source .venv/bin/activate

pip install -r requirements.txt
pip install -e .
```

Verify the CLI installed cleanly:
```bash
faultline --help
```

---

## 3. Set Up Local Ollama Models

Pull a local model sized for standard 4 GB+ VRAM GPUs (or CPU fallback):

```bash
# Recommended for code audits & GraphRAG Q&A
ollama pull qwen3.5:4b

# Lightweight fast alternative
ollama pull gemma4:e2b
```

Verify Ollama sees your models:
```bash
ollama list
```

> **Custom Ollama Storage Path (Windows):** If you store models on a secondary drive (for example `D:\ai_cache\ollama`), set `OLLAMA_MODELS` as a User environment variable so FaultLine Studio always discovers your models:
> ```powershell
> [Environment]::SetEnvironmentVariable("OLLAMA_MODELS", "D:\ai_cache\ollama", "User")
> \$env:OLLAMA_MODELS = "D:\ai_cache\ollama"
> ```

---

## 4. Commands to Run FaultLine

### A. Launch FaultLine Studio (Web UI)
Start the Studio server on `http://127.0.0.1:8420`:

```bash
# Index the current repository
faultline studio .

# Or point directly at another local repository
faultline studio /path/to/your-repo

# Alternative without activating .venv (Windows)
.\.venv\Scripts\python.exe cli.py studio .
```

Inside **`http://127.0.0.1:8420`**:
1. **Index any repo:** Keep the loaded folder, click **Browse**, or paste any public GitHub URL into the top bar and click **Index** (clones into `cloned_repos/`).
2. **Inspect Blast Radius:** Switch the left rail to **Top Risk** or **All**, click any file to highlight its upstream blast radius in **Neural Graph**, or double-click any node to open its source lines.
3. **Run Live Audits:** Pick your Ollama model in the top bar and click **File**, **Diff**, or **Top 5** under **AUDITOR**. Export results with **MD** or **SARIF**.
4. **Ask GraphRAG + Query Wave:** Open the **Ask GraphRAG** tab, enter a question, press **`Ctrl + Enter`**, and click **View Query Wave** to animate the 4-layer retrieval graph.
5. **Run Benchmark:** Open the **Benchmark** tab and click **Run Benchmark** to compare Standard Vector RAG vs. Hybrid GraphRAG on `tests/sample_repo/`.
6. **Clean Shutdown:** Click **Quit** in the top-right bar to stop the server and release PyTorch/Ollama memory.

---

### B. Headless CLI Commands

```bash
# 1. Instant static + graph risk triage (zero LLM cost)
faultline triage .

# 2. Trace upstream callers and affected files for a file or symbol
faultline blast-radius . src/context_bundler.py

# 3. Generate a zero-LLM GraphRAG review dossier (top risk files or git diff)
faultline bundle . --mode smart --top 5
faultline bundle . --mode diff

# 4. Run an Ollama bug audit on Git diff and export SARIF 2.1.0
faultline scan . --diff --sarif report.sarif

# 5. Run automated PR diff review (Markdown + SARIF) against a base branch
faultline pr-review . --base origin/main

# 6. Install or remove the FaultLine Git pre-commit hook
faultline install-hook .
faultline uninstall-hook .
```

---

### C. MCP Server (IDE / Agent Integration)
Run the local Model Context Protocol server over stdio:

```bash
python mcp_server.py
```

---

### D. Optional Streamlit UI
If you prefer the legacy Streamlit interface:

```bash
streamlit run app.py
```

---

### E. Run the Test Suite
Verify parser, graph, bundler, PR reviewer, and Studio API endpoints:

```bash
python -m pytest -v
```

---

## 5. Quick Troubleshooting

* **Port `8420` already in use (`WinError 10048` on Windows):** Stop the existing process and relaunch Studio:
  ```powershell
  Get-NetTCPConnection -LocalPort 8420 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    Where-Object { \$_ -gt 0 } |
    ForEach-Object { Stop-Process -Id \$_ -Force }

  faultline studio .
  ```
* **No models listed in Studio dropdown:** Run `ollama list` in your terminal. If Ollama isn't running, start it with `ollama serve`, then refresh Studio (`Ctrl + Shift + R`).
* **Empty file list on a freshly cloned repo:** Switch the left-rail filter from **Git Diff** to **Top Risk** or **All** (fresh clones have no uncommitted diff).