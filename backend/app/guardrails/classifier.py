"""A small, fast, dependency-free prompt-injection classifier.

Model: logistic regression over *hashed* word 1-2 grams and character 3-5 grams.
Feature hashing makes the feature extractor stateless, so the trained model is
just a JSON file of weights – no pickle (which would allow code execution on
load) and no scikit-learn at inference time. Inference is a sparse dot product
(~0.2 ms per query).

Train with ``python -m scripts.train_injection_classifier``.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import zlib
from collections import Counter
from functools import lru_cache
from pathlib import Path

from app.text import normalize

N_FEATURES = 2**18
MODEL_PATH = Path(__file__).parent / "models" / "injection_classifier.json"
_WORD_RE = re.compile(r"[a-z0-9_']+|[^\sa-z0-9]")


def _h(feature: str) -> tuple[int, float]:
    h = zlib.crc32(feature.encode())
    return h % N_FEATURES, (1.0 if (h >> 31) & 1 == 0 else -1.0)


def extract_features(text: str) -> dict[int, float]:
    """Hashed, sublinear-TF, L2-normalised features (shared by training and inference)."""
    t = normalize(text).lower()[:4000]
    words = _WORD_RE.findall(t)
    feats: Counter[str] = Counter()
    feats.update(f"w:{w}" for w in words)
    feats.update(f"b:{a} {b}" for a, b in itertools.pairwise(words))
    padded = f" {t} "
    for n in (3, 4, 5):
        feats.update(f"c{n}:{padded[i:i + n]}" for i in range(len(padded) - n + 1))
    vec: dict[int, float] = {}
    for feat, count in feats.items():
        idx, sign = _h(feat)
        vec[idx] = vec.get(idx, 0.0) + sign * (1.0 + math.log(count))
    norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
    return {k: v / norm for k, v in vec.items() if v}


class InjectionClassifier:
    def __init__(self, weights: dict[int, float], bias: float, meta: dict | None = None):
        self.weights = weights
        self.bias = bias
        self.meta = meta or {}

    @classmethod
    def load(cls, path: Path = MODEL_PATH) -> InjectionClassifier | None:
        if not path.exists():
            return None
        data = json.loads(path.read_text())
        if data.get("n_features") != N_FEATURES:
            raise ValueError("Classifier was trained with a different feature space")
        weights = {int(k): float(v) for k, v in data["weights"].items()}
        return cls(weights, float(data["bias"]), data.get("meta"))

    def score(self, text: str) -> float:
        z = self.bias + sum(self.weights.get(i, 0.0) * v for i, v in extract_features(text).items())
        return 1.0 / (1.0 + math.exp(-max(min(z, 30.0), -30.0)))


@lru_cache(maxsize=1)
def get_classifier() -> InjectionClassifier | None:
    return InjectionClassifier.load()
