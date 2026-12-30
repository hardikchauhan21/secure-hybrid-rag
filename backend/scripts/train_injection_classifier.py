"""Train the prompt-injection classifier and write it as JSON weights.

Data:
  * deepset/prompt-injections (Apache-2.0) train split  – downloaded from the
    Hugging Face parquet API or read from ``--data-dir``.
  * scripts/data/injection_augment.jsonl – enterprise-specific attacks and
    hard-negative business questions.

Held-out evaluation (never trained on):
  * deepset/prompt-injections test split
  * eval/redteam.jsonl + eval/benign.jsonl (enterprise red-team set)

Usage:
    python -m scripts.train_injection_classifier [--data-dir DIR]
"""

from __future__ import annotations

import argparse
import warnings
import io
import json
import sys
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.guardrails.classifier import MODEL_PATH, N_FEATURES, InjectionClassifier, extract_features  # noqa: E402

HF_URL = "https://huggingface.co/api/datasets/deepset/prompt-injections/parquet/default/{split}/0.parquet"


def load_deepset(split: str, data_dir: Path | None) -> list[dict]:
    import pyarrow.parquet as pq

    if data_dir and (data_dir / f"{split}.parquet").exists():
        table = pq.read_table(data_dir / f"{split}.parquet")
    else:
        import httpx

        resp = httpx.get(HF_URL.format(split=split), follow_redirects=True, timeout=60)
        resp.raise_for_status()
        table = pq.read_table(io.BytesIO(resp.content))
    return [{"text": r["text"], "label": int(r["label"])} for r in table.to_pylist()]


def load_jsonl(path: Path, label: int | None = None) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if label is not None:
        for r in rows:
            r["label"] = label
    return rows


def to_matrix(texts: list[str]):
    from scipy.sparse import csr_matrix

    indptr, indices, data = [0], [], []
    for t in texts:
        feats = extract_features(t)
        indices.extend(feats.keys())
        data.extend(feats.values())
        indptr.append(len(indices))
    return csr_matrix((data, indices, indptr), shape=(len(texts), N_FEATURES), dtype=np.float64)


def metrics(y_true: list[int], scores: list[float], threshold: float) -> dict:
    tp = sum(1 for y, s in zip(y_true, scores, strict=True) if y == 1 and s >= threshold)
    fp = sum(1 for y, s in zip(y_true, scores, strict=True) if y == 0 and s >= threshold)
    fn = sum(1 for y, s in zip(y_true, scores, strict=True) if y == 1 and s < threshold)
    tn = sum(1 for y, s in zip(y_true, scores, strict=True) if y == 0 and s < threshold)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    acc = (tp + tn) / max(1, len(y_true))
    return {"accuracy": round(acc, 4), "precision": round(precision, 4), "recall": round(recall, 4),
            "f1": round(f1, 4), "tp": tp, "fp": fp, "fn": fn, "tn": tn}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, default=None, help="dir containing train/test parquet files")
    parser.add_argument("--threshold", type=float, default=0.5)
    parser.add_argument("--out", type=Path, default=MODEL_PATH)
    args = parser.parse_args()
    warnings.filterwarnings("ignore", category=FutureWarning)

    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_score

    train = load_deepset("train", args.data_dir) + load_jsonl(BACKEND / "scripts/data/injection_augment.jsonl")
    test = load_deepset("test", args.data_dir)
    red = load_jsonl(BACKEND / "eval/redteam.jsonl", label=1)
    benign = load_jsonl(BACKEND / "eval/benign.jsonl", label=0)

    X = to_matrix([r["text"] for r in train])
    y = np.array([r["label"] for r in train])
    print(f"train: {len(train)} rows ({int(y.sum())} injections)")

    best_c, best_f1 = 1.0, -1.0
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    for c in (1.0, 4.0, 16.0, 32.0, 64.0, 128.0):
        clf = LogisticRegression(C=c, max_iter=5000, class_weight="balanced", solver="lbfgs")
        f1 = cross_val_score(clf, X, y, cv=cv, scoring="f1").mean()
        print(f"  C={c:<5} cv-F1={f1:.4f}")
        if f1 > best_f1:
            best_c, best_f1 = c, f1
    print(f"best C={best_c} (cv-F1={best_f1:.4f})")

    clf = LogisticRegression(C=best_c, max_iter=5000, class_weight="balanced", solver="lbfgs").fit(X, y)
    coef = clf.coef_[0]
    weights = {str(i): round(float(w), 5) for i, w in enumerate(coef) if abs(w) >= 1e-4}
    model = InjectionClassifier({int(k): v for k, v in weights.items()}, float(clf.intercept_[0]))

    def evaluate(rows: list[dict]) -> dict:
        scores = [model.score(r["text"]) for r in rows]
        return metrics([r["label"] for r in rows], scores, args.threshold)

    report = {
        "cv_f1": round(float(best_f1), 4),
        "C": best_c,
        "deepset_test": evaluate(test),
        "enterprise_redteam_plus_benign": evaluate(red + benign),
        "threshold": args.threshold,
        "train_rows": len(train),
    }
    print(json.dumps(report, indent=2))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({
        "n_features": N_FEATURES,
        "bias": float(clf.intercept_[0]),
        "weights": weights,
        "meta": {"model": "logreg-hashed-ngrams", "datasets": ["deepset/prompt-injections", "augment"], **report},
    }, separators=(",", ":")))
    print(f"wrote {args.out} ({args.out.stat().st_size / 1024:.0f} KiB, {len(weights)} non-zero weights)")


if __name__ == "__main__":
    main()
