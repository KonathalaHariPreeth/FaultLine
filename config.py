import os
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
from pathlib import Path

# --- Cache Safety Net (Keep Heavy Models Off C: Drive) ---
os.environ.setdefault("HF_HOME", r"D:\ai_cache\huggingface")
os.environ.setdefault("OLLAMA_MODELS", r"D:\ai_cache\ollama")

# --- Project Paths ---
PROJECT_ROOT = Path(__file__).resolve().parent
DATA_DIR = PROJECT_ROOT / "data"
CHROMA_DIR = DATA_DIR / "chroma_db"
GRAPHS_DIR = DATA_DIR / "graphs"
SAMPLE_REPO_DIR = PROJECT_ROOT / "tests" / "sample_repo"

# Ensure local storage directories exist
CHROMA_DIR.mkdir(parents=True, exist_ok=True)
GRAPHS_DIR.mkdir(parents=True, exist_ok=True)

# --- Local Model Identifiers (100% Free & Local) ---
# Embeddings & Re-ranker run on CPU to leave all 6GB VRAM for Ollama
EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"
RERANKER_MODEL_NAME = "cross-encoder/ms-marco-MiniLM-L-6-v2"
EMBEDDING_DEVICE = "auto"
RERANKER_DEVICE = "cpu"

# Local Ollama Coding LLM (switch to "qwen3.5:4b" for faster generation)
OLLAMA_MODEL_NAME = "qwen3.5:4b"
OLLAMA_TEMPERATURE = 0.1  # Low temperature for deterministic bug localization

# --- Retrieval & GraphRAG Hyperparameters ---
VECTOR_TOP_K = 6          # Initial semantic candidates from ChromaDB
GRAPH_HOPS = 1            # 1–2 hop neighbor expansion in NetworkX
MAX_GRAPH_CANDIDATES = 20 # Cap expanded nodes before Cross-Encoder re-ranking
RERANK_TOP_N = 5          # Final high-precision contexts sent to the LLM

# --- Parser Ignore Rules ---
IGNORED_DIRS = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    "node_modules",
    "dist",
    "build",
    ".eggs",
}
