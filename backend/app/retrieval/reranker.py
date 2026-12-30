"""Cross-encoder reranking (question, passage) -> relevance probability.

A bi-encoder (bge-small) embeds the question and the passage separately; a cross-encoder
reads them *together*, which is far better at deciding whether a sentence actually answers
a question ("time off for a baby" vs "16 weeks of parental leave"). It is too slow to search
a whole corpus, so it only re-scores the handful of retrieved chunks / candidate sentences.

Suggested model: ``Xenova/ms-marco-MiniLM-L-6-v2`` (Apache-2.0, 80 MB, ONNX on CPU via fastembed).
**Opt-in** (``RERANKER_MODEL=...``). Measured on this repo's dev splits it did not improve offline
answers – the remaining failures need world knowledge ("wine from a customer" -> "gifts", scored
0.000 by the model) – and it added ~100 ms per question. It is kept for larger corpora where
ranking many near-duplicate passages matters more.
"""

from __future__ import annotations

import logging
import math
import os

logger = logging.getLogger(__name__)


class CrossEncoderReranker:
    def __init__(self, model_name: str):
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        self._model = TextCrossEncoder(model_name)
        self.name = model_name

    def score(self, query: str, passages: list[str]) -> list[float]:
        """Relevance probabilities in [0, 1] (sigmoid of the ms-marco logit)."""
        if not passages:
            return []
        logits = self._model.rerank(query, [p[:2000] for p in passages], batch_size=32)
        return [1.0 / (1.0 + math.exp(-max(min(float(x), 30.0), -30.0))) for x in logits]


def build_reranker(model_name: str | None, embedding_provider: str) -> CrossEncoderReranker | None:
    if not model_name or embedding_provider != "fastembed":
        return None
    try:
        return CrossEncoderReranker(model_name)
    except Exception as exc:  # offline without the model: fall back to bi-encoder scoring
        logger.warning("reranker %s unavailable, using embedding similarity only: %s", model_name, exc)
        return None
