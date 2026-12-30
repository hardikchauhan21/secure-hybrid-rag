"""Dense and sparse encoders.

* :class:`FastEmbedEmbedder` – ONNX ``BAAI/bge-small-en-v1.5`` (384-d) via fastembed.
  Runs on CPU, no torch needed, uses query/passage instructions correctly.
* :class:`HashEmbedder` – deterministic feature-hashing embedder with zero
  downloads. Used in tests/CI and as an automatic fallback.
* :class:`BM25SparseEncoder` – BM25 term weights as Qdrant sparse vectors. The
  IDF part is applied server-side by Qdrant (``Modifier.IDF``), so the index
  stays correct as documents are added or deleted.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
from collections import Counter
from typing import Protocol

import numpy as np

from app.text import stable_hash, tokenize

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    name: str
    dim: int

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class HashEmbedder:
    """Signed feature hashing of unigrams + bigrams, L2-normalised."""

    def __init__(self, dim: int = 512):
        self.dim = dim
        self.name = f"hash-{dim}"

    def _vec(self, text: str) -> list[float]:
        toks = tokenize(text)
        feats = toks + [f"{a}_{b}" for a, b in itertools.pairwise(toks)]
        v = np.zeros(self.dim, dtype=np.float32)
        for f in feats:
            h = hashlib.blake2b(f.encode(), digest_size=8).digest()
            idx = int.from_bytes(h[:4], "little") % self.dim
            v[idx] += 1.0 if h[4] & 1 else -1.0
        n = float(np.linalg.norm(v))
        return (v / n).tolist() if n else v.tolist()

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vec(text)


class FastEmbedEmbedder:
    def __init__(self, model_name: str = "BAAI/bge-small-en-v1.5"):
        os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
        from fastembed import TextEmbedding

        self._model = TextEmbedding(model_name)
        self.name = model_name
        self.dim = len(next(iter(self._model.embed(["dimension probe"]))))

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.passage_embed(texts, batch_size=32)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed(text))).tolist()


def build_embedder(provider: str, model_name: str) -> Embedder:
    if provider == "fastembed":
        try:
            return FastEmbedEmbedder(model_name)
        except Exception as exc:  # network / install issue → still serve requests
            logger.warning("fastembed unavailable (%s); falling back to HashEmbedder", exc)
    return HashEmbedder()


class BM25SparseEncoder:
    """Produces BM25 TF-saturation weights; IDF is applied by Qdrant."""

    def __init__(self, k1: float = 1.2, b: float = 0.75, avg_len: float = 120.0):
        self.k1, self.b, self.avg_len = k1, b, avg_len

    def encode_document(self, text: str) -> tuple[list[int], list[float]]:
        toks = tokenize(text)
        if not toks:
            return [], []
        counts = Counter(toks)
        norm = self.k1 * (1 - self.b + self.b * len(toks) / self.avg_len)
        weights: dict[int, float] = {}
        for tok, tf in counts.items():
            idx = stable_hash(tok)
            weights[idx] = weights.get(idx, 0.0) + tf * (self.k1 + 1) / (tf + norm)
        return list(weights.keys()), list(weights.values())

    def encode_query(self, text: str) -> tuple[list[int], list[float]]:
        idx = sorted({stable_hash(t) for t in tokenize(text)})
        return idx, [1.0] * len(idx)
