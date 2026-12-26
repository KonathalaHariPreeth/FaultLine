# ⚡ Quick Start Guide

Get **FaultLine** running locally in under 5 minutes—100% free, offline, and private.

---

## 1. Prerequisites

| Requirement | Recommended | Download |
| :--- | :--- | :--- |
| **Python** | 3.10 – 3.12 | [python.org](https://www.python.org/downloads/) |
| **Ollama** | Latest (running in background) | [ollama.com](https://ollama.com/download) |
| **Git** | Any recent version | [git-scm.com](https://git-scm.com/) |

> **Hardware tip:** Works on CPU or GPU. On a **4 GB VRAM GPU** (e.g., RTX 3050), 2B–4B quantized models run smoothly with zero cloud API costs.

---

## 2. Pull a Local Ollama Model

Open a terminal and verify Ollama is running, then pull at least one model:

```bash
# Fast & accurate for code audits on 4 GB VRAM (recommended)
ollama pull qwen2.5-coder:3b

# Optional alternatives
ollama pull qwen3.5:4b
ollama pull gemma4:e2b