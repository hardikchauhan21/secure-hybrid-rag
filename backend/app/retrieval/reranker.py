"""Cross-encoder reranking (question, passage) -> relevance probability.

A bi-encoder (bge-small) embeds the question and the passage separately; a cross-encoder
reads them *together*, which is far better at deciding whether a sentence actually answers
a question ("time off for a baby" vs "16 weeks of parental leave"). It is too slow to search
a whole corpus, so it only re-scores the handful of retrieved chunks / candidate sentences.

Suggested model: ``Xenova/ms-marco-MiniLM-L-6-v2`` (Apache-2.0, 80 MB, ONNX on CPU via fastembed).
**Opt-in** (``RERANKER_MODEL=...``): a strict relevance mode for large corpora served without an LLM.
When set, the agent reranks the whole fused candidate pool, the cross-encoder's probability replaces
the grader's heuristic, and sentences need its support to become an answer. Measured with 10,369
on-topic distractor documents, it restored "not found" answers from 0.38 to 1.0 – but it refuses most
paraphrased questions ("money for working from home" vs "remote work stipend") and adds 0.2-0.5 s per
question, so it is off by default (docs/EVALUATION.md).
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
