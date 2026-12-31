"""Do two cited documents disagree? The rules, and the rules plus an LLM judge, on labelled sentence pairs.

``eval/conflict_pairs.jsonl``: 92 pairs, each a statement from one document and one from another, labelled
``contradict`` or ``consistent``. The consistent pairs are the hard ones: paraphrases, one side adding detail, two
cases of one rule ("under 2,000" / "2,000 or more"), other groups of people, other topics. ``dev`` (44) was used to
write the rules, the judge prompt and the similarity threshold; ``test`` (48) was written before the code it tests
and run once per version (t37-t48, pairs that share few words, were added for the similarity gate). The pairs were written by
the project's author (an AI assistant): treat the scores as regression tests, not as a benchmark.

Each pair is scored through ``find_conflicts`` exactly as an answer is: two documents, one sentence each.

Usage::

    python -m scripts.evaluate_conflicts                       # rules only (no network)
    python -m scripts.evaluate_conflicts --llm-url http://127.0.0.1:8081/v1 --llm-model qwen2.5-7b-instruct
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.freshness import find_conflicts
from app.llm.client import OpenAICompatibleLLM

EVAL = Path(__file__).resolve().parents[1] / "eval"


def score(rows: list[dict], llm, embed=None) -> dict:
    tp = fp = fn = tn = 0
    started = time.perf_counter()
    detail = []
    for r in rows:
        chunks = [SimpleNamespace(doc_id="a", title="A", text=r["a"]), SimpleNamespace(doc_id="b", title="B", text=r["b"])]
        found = find_conflicts(chunks, llm=llm, embed=embed)
        flagged, gold = bool(found), r["label"] == "contradict"
        tp, fp = tp + (flagged and gold), fp + (flagged and not gold)
        fn, tn = fn + (gold and not flagged), tn + (not gold and not flagged)
        detail.append({"id": r["id"], "kind": r["kind"], "label": r["label"], "flagged": flagged,
                       "by": found[0]["kind"] if found else None})
    return {"pairs": len(rows), "contradictions": tp + fn, "caught": tp, "false_alarms": fp,
            "recall": round(tp / (tp + fn), 3) if tp + fn else None,
            "precision": round(tp / (tp + fp), 3) if tp + fp else None,
            "seconds": round(time.perf_counter() - started, 1), "detail": detail}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--llm-url", help="OpenAI-compatible endpoint for the judge (e.g. llama.cpp's llama-server)")
    parser.add_argument("--llm-model", default="qwen2.5-7b-instruct")
    parser.add_argument("--splits", nargs="+", default=["dev", "test", "test2"], choices=["dev", "test", "test2"])
    parser.add_argument("--out", type=Path, default=EVAL / "results" / "conflicts")
    args = parser.parse_args()

    rows = [json.loads(line) for line in (EVAL / "conflict_pairs.jsonl").read_text().splitlines() if line.strip()]
    setups: dict[str, tuple] = {"rules": (None, None)}
    if args.llm_url:
        from app.retrieval.embeddings import FastEmbedEmbedder

        llm = OpenAICompatibleLLM(provider="local", base_url=args.llm_url, api_key="", model=args.llm_model,
                                  fast_model=args.llm_model, timeout=120)
        setups[f"rules+judge ({args.llm_model}), shared words"] = (llm, None)
        setups[f"rules+judge ({args.llm_model}), shared words or meaning"] = (
            llm, FastEmbedEmbedder().embed_documents)
    results = {name: {split: score([r for r in rows if r["split"] == split], llm, embed) for split in args.splits}
               for name, (llm, embed) in setups.items()}

    args.out.mkdir(parents=True, exist_ok=True)
    name = "conflicts" + ("_" + args.llm_model if args.llm_url else "_rules")
    (args.out / f"{name}.json").write_text(json.dumps(results, indent=2) + "\n")
    lines = ["# Sources that disagree", "", "| Setup | Split | Contradictions caught | False alarms | Seconds |",
             "|---|---|---|---|---|"]
    for setup, by_split in results.items():
        for split, m in by_split.items():
            lines.append(f"| {setup} | {split} | {m['caught']} / {m['contradictions']} ({m['recall']:.0%}) | "
                         f"{m['false_alarms']} / {m['pairs'] - m['contradictions']} | {m['seconds']} |")
            print(lines[-1])
    lines += ["", "Missed or false alarms:", ""]
    for setup, by_split in results.items():
        for split, m in by_split.items():
            wrong = [d for d in m["detail"] if d["flagged"] != (d["label"] == "contradict")]
            lines += [f"- {setup}, {split}: " + (", ".join(f"{d['id']} ({d['kind']})" for d in wrong) or "none")]
    (args.out / f"{name}.md").write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main()
