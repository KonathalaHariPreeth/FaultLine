# FaultLine Quickstart

## 1. Clone & Install

```bash
git clone https://github.com/KonathalaHariPreeth/FaultLine.git
cd FaultLine
python -m venv .venv
# Windows PowerShell
.venv\Scripts\Activate.ps1
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
pip install -e .
```

## 2. Verify Tests

```bash
python -m pytest -v
```

## 3. Launch FaultLine Studio

```bash
faultline studio .
```

Open **http://127.0.0.1:8420** to inspect the knowledge graph, blast radius, and benchmark views.

## 4. CLI & MCP Notes

* Run headless CLI commands from `D:\FaultLine` (or any target repository path).
* Connect AI IDEs to `mcp_server.py` over stdio for graph-backed context.
* Keep Ollama running locally if you want local LLM synthesis alongside vector/graph retrieval.
