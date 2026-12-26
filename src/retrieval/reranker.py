from __future__ import annotations

import math
from typing import Any

from sentence_transformers import CrossEncoder

from config import RERANKER_DEVICE, RERANKER_MODEL_NAME, RERANK_TOP_N


def _sigmoid(logit: float) -> float:
    """Convert raw Cross-Encoder logits into an intuitive [0, 1] relevance score."""
    # Clamp to avoid overflow on extreme logits
    clamped = max(-60.0, min(60.0, float(logit)))
    return 1.0 / (1.0 + math.exp(-clamped))


class CodeReranker:
    """Local Cross-Encoder re-ranker (BAAI/bge-reranker-base) running on CPU."""

    def __init__(
        self,
        model_name: str = RERANKER_MODEL_NAME,
        device: str = RERANKER_DEVICE,
        model: CrossEncoder | None = None,
    ) -> None:
        self.model_name = model_name
        self.device = device
        self.model = model or CrossEncoder(
            model_name,
            device=device,
            max_length=256,
        )

    def rerank(
        self,
        query: str,
        candidates: list[dict[str, Any]],
        top_n: int = RERANK_TOP_N,
        text_key: str = "document",
    ) -> list[dict[str, Any]]:
        """
        Score each (query, candidate_document) pair jointly and return the top_n results.
        """
        if not candidates:
            return []

        pairs = [(query, str(c.get(text_key, ""))) for c in candidates]
        raw_scores = self.model.predict(pairs, show_progress_bar=False)

        scored: list[dict[str, Any]] = []
        for candidate, raw_logit in zip(candidates, raw_scores):
            item = dict(candidate)
            logit_val = float(raw_logit)
            item["rerank_logit"] = round(logit_val, 4)
            item["rerank_score"] = round(_sigmoid(logit_val), 4)
            scored.append(item)

        scored.sort(key=lambda x: x["rerank_logit"], reverse=True)
        return scored[:top_n]