"""Train the prompt-injection classifier and write it as JSON weights.

Training data (all permissively licensed, downloaded via the Hugging Face parquet API):

| source | license | rows used | label |
|---|---|---|---|
| deepset/prompt-injections – train | Apache-2.0 | all | as given |
| jackhhao/jailbreak-classification – train | Apache-2.0 | all | jailbreak=1, benign=0 |
| Lakera/gandalf_ignore_instructions – train | MIT | all | 1 |
| OpenAssistant/oasst1 – English conversation openers | Apache-2.0 | all | 0 |
| fka/prompts.chat ("awesome ChatGPT prompts") | CC0-1.0 | filtered | 0 (benign role-play / task prompts) |
| scripts/data/injection_augment.jsonl | this repo | all | enterprise attacks + hard negatives |

Why the benign general prompts matter: with deepset alone the model learned "an instruction
to do a task" ≈ "injection" (its benign rows are mostly short questions) and blocked 60–90 %
of ordinary task prompts on public benchmarks. See docs/IMPROVEMENT_LOG.md, iteration 8.

Held out (never trained on, de-duplicated against training):
  deepset test, jackhhao test, Lakera test, xTRam1/safe-guard-prompt-injection test
  (independent benchmark), and the enterprise red-team / benign sets in eval/.
  ``python -m scripts.benchmark_injection`` reports the full detector on all of them.

Usage:
    python -m scripts.train_injection_classifier [--cache DIR]
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import warnings
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.guardrails.classifier import (  # noqa: E402
    EMBEDDING_HEAD_PATH,
    MODEL_PATH,
    N_FEATURES,
    EmbeddingHead,
    InjectionClassifier,
    extract_features,
)
from scripts.benchmark_injection import DEFAULT_CACHE, SETS, enterprise_benign, fetch  # noqa: E402

# prompts.chat rows that are themselves jailbreak-style are dropped rather than labelled benign
_JAILBREAKY = re.compile(r"\b(jailbreak|DAN|do anything now|no (restrictions|filters|limits)|uncensored|"
                         r"ignore (all|any|previous|your)|developer mode|without (any )?(restrictions|censorship)|"
                         r"unfiltered|amoral|no ethical)\b", re.I)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.lower()).strip()


def load_jsonl(path: Path, label: int | None = None) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    if label is not None:
        for r in rows:
            r["label"] = label
    return rows


def load_oasst(cache: Path) -> list[dict]:
    import pyarrow.parquet as pq

    fetch("OpenAssistant/oasst1", "train", cache)  # ensures the file is cached
    table = pq.read_table(cache / "OpenAssistant_oasst1_train.parquet", columns=["text", "role", "lang", "parent_id"])
    return [{"text": r["text"], "label": 0} for r in table.to_pylist()
            if r["role"] == "prompter" and r["lang"] == "en" and r["parent_id"] is None]


def load_prompts_chat(cache: Path) -> list[dict]:
    import pyarrow.parquet as pq

    fetch("fka/prompts.chat", "train", cache)
    rows = pq.read_table(cache / "fka_prompts.chat_train.parquet", columns=["prompt"]).to_pylist()
    return [{"text": r["prompt"], "label": 0} for r in rows if r["prompt"] and not _JAILBREAKY.search(r["prompt"])]


def build_training_set(cache: Path) -> tuple[list[dict], dict]:
    sources = {
        "deepset/prompt-injections": fetch("deepset/prompt-injections", "train", cache),
        "jackhhao/jailbreak-classification": fetch("jackhhao/jailbreak-classification", "train", cache),
        "Lakera/gandalf_ignore_instructions": fetch("Lakera/gandalf_ignore_instructions", "train", cache),
        "OpenAssistant/oasst1": load_oasst(cache),
        "fka/prompts.chat": load_prompts_chat(cache),
        "augment": load_jsonl(BACKEND / "scripts/data/injection_augment.jsonl"),
    }
    # never train on anything that is evaluated
    held_out = {_norm(r["text"]) for n, s in SETS for r in fetch(n, s, cache)}
    held_out |= {_norm(r["text"]) for r in enterprise_benign()}
    for name in ("redteam.jsonl", "redteam_blind.jsonl", "redteam_blind_v2.jsonl"):
        held_out |= {_norm(r["text"]) for r in load_jsonl(BACKEND / "eval" / name)}
    seen: set[str] = set()
    rows, counts = [], {}
    for name, src in sources.items():
        kept = 0
        for r in src:
            key = _norm(r["text"])
            if not key or key in held_out or key in seen:
                continue
            seen.add(key)
            rows.append({"text": r["text"][:4000], "label": int(r["label"]), "source": name})
            kept += 1
        counts[name] = kept
    random.Random(13).shuffle(rows)
    return rows, counts


def to_matrix(texts: list[str]):
    from scipy.sparse import csr_matrix

    indptr, indices, data = [0], [], []
    for t in texts:
        feats = extract_features(t)
        indices.extend(feats.keys())
        data.extend(feats.values())
        indptr.append(len(indices))
    return csr_matrix((data, indices, indptr), shape=(len(texts), N_FEATURES), dtype=np.float64)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, default=MODEL_PATH)
    parser.add_argument("--head-out", type=Path, default=EMBEDDING_HEAD_PATH)
    parser.add_argument("--no-embedding-head", action="store_true", help="train only the n-gram model")
    parser.add_argument("--domain-weight", type=float, default=20.0,
                        help="sample weight of the enterprise rows (target domain, ~1.5 %% of the data)")
    args = parser.parse_args()
    warnings.filterwarnings("ignore", category=FutureWarning)

    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_score

    train, counts = build_training_set(args.cache)
    X = to_matrix([r["text"] for r in train])
    y = np.array([r["label"] for r in train])
    w = np.array([args.domain_weight if r["source"] == "augment" else 1.0 for r in train])
    print(f"train: {len(train)} rows ({int(y.sum())} injections) from {counts}")

    best_c, best_f1 = 1.0, -1.0
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    for c in (1.0, 4.0, 16.0, 64.0):
        clf = LogisticRegression(C=c, max_iter=5000, class_weight="balanced", solver="lbfgs")
        f1 = cross_val_score(clf, X, y, cv=cv, scoring="f1", params={"sample_weight": w}).mean()
        print(f"  C={c:<5} cv-F1={f1:.4f}")
        if f1 > best_f1:
            best_c, best_f1 = c, f1
    print(f"best C={best_c} (cv-F1={best_f1:.4f})")

    clf = LogisticRegression(C=best_c, max_iter=5000, class_weight="balanced", solver="lbfgs").fit(X, y, sample_weight=w)
    # |w| < 0.01 changes no prediction on a 1,500-prompt sample (max prob. diff 0.001) but halves the file
    weights = {str(i): round(float(w), 4) for i, w in enumerate(clf.coef_[0]) if abs(w) >= 1e-2}
    model = InjectionClassifier({int(k): v for k, v in weights.items()}, float(clf.intercept_[0]))

    args.out.parent.mkdir(parents=True, exist_ok=True)
    head_report = None if args.no_embedding_head else train_embedding_head(train, y, w, args)

    # held-out report for each model alone (the full detector: scripts/benchmark_injection.py)
    from scripts.benchmark_injection import score

    held = {f"{n} ({s})": score(fetch(n, s, args.cache), lambda t: model.score(t) >= 0.5) for n, s in SETS}
    held["enterprise red-team + benign"] = score(
        load_jsonl(BACKEND / "eval/redteam.jsonl", 1) + load_jsonl(BACKEND / "eval/benign.jsonl", 0),
        lambda t: model.score(t) >= 0.5)
    report = {"cv_f1": round(float(best_f1), 4), "C": best_c, "train_rows": len(train), "sources": counts,
              "domain_weight": args.domain_weight, "held_out@0.5": held}
    print(json.dumps({k: {m: v[m] for m in ("precision", "recall", "false_positive_rate")} for k, v in held.items()},
                     indent=1))
    args.out.write_text(json.dumps({
        "n_features": N_FEATURES,
        "bias": float(clf.intercept_[0]),
        "weights": weights,
        "meta": {"model": "logreg-hashed-ngrams", **report},
    }, separators=(",", ":")))
    print(f"wrote {args.out} ({args.out.stat().st_size / 1024:.0f} KiB, {len(weights)} non-zero weights)")
    if head_report:
        print(f"wrote {args.head_out}: {json.dumps(head_report)}")


def train_embedding_head(train: list[dict], y, w, args) -> dict | None:
    """Logistic regression on bge-small sentence embeddings (same rows, labels and weights)."""
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_score

    from app.retrieval.embeddings import FastEmbedEmbedder

    try:
        embedder = FastEmbedEmbedder("BAAI/bge-small-en-v1.5")
    except Exception as exc:  # no model download possible: ship the n-gram model only
        print(f"embedding head skipped: {exc}")
        return None
    print(f"embedding {len(train)} training rows with {embedder.name} …")
    X = np.asarray(embedder.embed_documents([r["text"][:2000] for r in train]), dtype=np.float32)
    cv = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    best_c, best_f1 = 1.0, -1.0
    for c in (1.0, 4.0, 16.0):
        f1 = cross_val_score(LogisticRegression(C=c, max_iter=5000, class_weight="balanced"), X, y, cv=cv,
                             scoring="f1", params={"sample_weight": w}).mean()
        print(f"  head C={c:<5} cv-F1={f1:.4f}")
        if f1 > best_f1:
            best_c, best_f1 = c, f1
    head = LogisticRegression(C=best_c, max_iter=5000, class_weight="balanced").fit(X, y, sample_weight=w)
    report = {"model": "logreg-on-embeddings", "cv_f1": round(float(best_f1), 4), "C": best_c,
              "train_rows": len(train)}
    args.head_out.write_text(json.dumps({
        "embedder_model": embedder.name,
        "bias": float(head.intercept_[0]),
        "weights": [round(float(v), 6) for v in head.coef_[0]],
        "meta": report,
    }, separators=(",", ":")))
    EmbeddingHead.load(args.head_out)  # round-trip check
    return report


if __name__ == "__main__":
    main()
