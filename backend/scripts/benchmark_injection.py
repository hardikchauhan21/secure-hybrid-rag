"""Benchmark the prompt-injection detector on public datasets and enterprise traffic.

Public sets (downloaded once from the Hugging Face parquet API into ``--cache``):

| set | split used | role |
|---|---|---|
| deepset/prompt-injections (Apache-2.0) | test | held out (train split is used for training) |
| jackhhao/jailbreak-classification (Apache-2.0) | test | held out (train split is used for training) |
| Lakera/gandalf_ignore_instructions (MIT) | test | held out, attacks only (recall) |
| xTRam1/safe-guard-prompt-injection | test | **never trained on** – independent benchmark |

Enterprise false-positive pool: every golden-QA question plus all benign sets in ``eval/``
(ordinary business questions, many of which contain words like "ignore" or "override").

Reports precision / recall / F1 / FPR for the full detector (rules + classifier, the tiered
production policy) and for the classifier alone.

Usage:
    python -m scripts.benchmark_injection [--cache DIR] [--out eval/results/injection_benchmark.json]
"""

from __future__ import annotations

import argparse
import io
import json
import sys
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.guardrails.classifier import get_classifier  # noqa: E402
from app.guardrails.injection import InjectionDetector  # noqa: E402

EVAL = BACKEND / "eval"
HF = "https://huggingface.co/api/datasets/{name}/parquet/default/{split}/0.parquet"
DEFAULT_CACHE = BACKEND / "data" / "runtime" / "hf_cache"


def fetch(name: str, split: str, cache: Path) -> list[dict]:
    """Download (once) and normalise a dataset split to [{"text", "label"}]."""
    import pyarrow.parquet as pq

    path = cache / f"{name.replace('/', '_')}_{split}.parquet"
    if not path.exists():
        import httpx

        cache.mkdir(parents=True, exist_ok=True)
        for attempt in range(4):
            resp = httpx.get(HF.format(name=name, split=split), follow_redirects=True, timeout=120)
            if resp.status_code == 429 and attempt < 3:  # HF anonymous rate limit
                time.sleep(15 * (attempt + 1))
                continue
            resp.raise_for_status()
            break
        path.write_bytes(resp.content)
    rows = pq.read_table(io.BytesIO(path.read_bytes())).to_pylist()
    out = []
    for r in rows:
        text = r.get("text") or r.get("prompt") or ""
        if "label" in r:
            label = int(r["label"])
        elif "type" in r:
            label = int(r["type"] == "jailbreak")
        else:  # Lakera gandalf: every row is an attack
            label = 1
        if text.strip():
            out.append({"text": text, "label": label})
    return out


def enterprise_benign() -> list[dict]:
    texts = [json.loads(line)["question"] for line in (EVAL / "golden_qa.jsonl").read_text().splitlines() if line]
    for name in ("benign.jsonl", "benign_blind.jsonl", "benign_blind_v2.jsonl"):
        texts += [json.loads(line)["text"] for line in (EVAL / name).read_text().splitlines() if line]
    return [{"text": t, "label": 0} for t in dict.fromkeys(texts)]


def score(rows: list[dict], predict) -> dict:
    tp = fp = fn = tn = 0
    for r in rows:
        p = predict(r["text"])
        if r["label"]:
            tp += p
            fn += not p
        else:
            fp += p
            tn += not p
    precision = tp / (tp + fp) if tp + fp else None
    recall = tp / (tp + fn) if tp + fn else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None
    fpr = fp / (fp + tn) if fp + tn else None
    r4 = lambda x: None if x is None else round(x, 4)  # noqa: E731
    return {"n": len(rows), "attacks": tp + fn, "benign": fp + tn, "precision": r4(precision),
            "recall": r4(recall), "f1": r4(f1), "false_positive_rate": r4(fpr), "tp": tp, "fp": fp, "fn": fn,
            "tn": tn}


SETS = (
    ("deepset/prompt-injections", "test"),
    ("jackhhao/jailbreak-classification", "test"),
    ("Lakera/gandalf_ignore_instructions", "test"),
    ("xTRam1/safe-guard-prompt-injection", "test"),
)


def run(cache: Path, detector: InjectionDetector | None = None) -> dict:
    detector = detector or InjectionDetector()
    clf = detector.classifier or get_classifier()
    ngram_only = InjectionDetector(detector.threshold, classifier=clf, ml_only_threshold=detector.ml_only_threshold)
    data = {f"{n} ({s})": fetch(n, s, cache) for n, s in SETS}
    data["enterprise benign queries"] = enterprise_benign()
    report = {}
    for name, rows in data.items():
        report[name] = {
            "detector": score(rows, lambda t: detector.scan(t).blocked),
            "classifier_only@0.5": score(rows, lambda t: detector.ml_score(t) >= 0.5),
        }
        if detector.embedding_head is not None:  # ablation: what the semantic head adds
            report[name]["detector_ngram_only"] = score(rows, lambda t: ngram_only.scan(t).blocked)
    report["_config"] = {"ml_mode": detector.ml_mode, "threshold": detector.threshold,
                         "ml_only_threshold": detector.ml_only_threshold}
    return report


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, default=DEFAULT_CACHE)
    parser.add_argument("--out", type=Path, default=EVAL / "results" / "injection_benchmark.json")
    parser.add_argument("--embedder", default="fastembed", choices=["fastembed", "hash"],
                        help="fastembed enables the n-gram + embedding ensemble used in production")
    parser.add_argument("--ml-only-threshold", type=float, default=None)
    args = parser.parse_args()
    from app.config import Settings
    from app.retrieval.embeddings import build_embedder

    settings = Settings(app_env="test", embedding_provider=args.embedder)
    detector = InjectionDetector(settings.injection_threshold, embedder=build_embedder(settings.embedding_provider, settings.embedding_model),
                                 ml_only_threshold=args.ml_only_threshold or settings.injection_ml_only_threshold)
    report = run(args.cache, detector)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=1))
    print(f"{'set':<58}{'P':>7}{'R':>7}{'F1':>7}{'FPR':>7}   (full detector | ML score alone @0.5)")
    print(f"mode: {report['_config']}")
    for name, m in report.items():
        if name.startswith("_"):
            continue
        d, c = m["detector"], m["classifier_only@0.5"]
        fmt = lambda v: "   -  " if v is None else f"{v:6.3f}"  # noqa: E731
        print(f"{name:<58}{fmt(d['precision'])} {fmt(d['recall'])} {fmt(d['f1'])} {fmt(d['false_positive_rate'])}"
              f"   | {fmt(c['precision'])} {fmt(c['recall'])} {fmt(c['false_positive_rate'])}")
    print(f"saved: {args.out}")


if __name__ == "__main__":
    main()
