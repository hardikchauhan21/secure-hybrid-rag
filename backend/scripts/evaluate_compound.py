"""Compound questions: two golden questions asked as one, offline, with and without splitting.

The pairs are built mechanically, not written: the answerable golden questions of each user are shuffled with a
fixed seed and joined two by two ("<first>, and <second>?"). dev pairs come from the dev and calc_dev splits,
test pairs from test and calc_test, so the held-out pairs are held out too. A pair is correct when the answer
holds the key facts of both questions, and cited when both source documents are cited.

Each pair is asked twice: as the copilot answers it (split into parts) and with splitting turned off, the way
it was answered before.

Usage:
    python -m scripts.evaluate_compound [--embedder fastembed|hash] [--splits dev test] [--out DIR]
    python -m scripts.evaluate_compound --local-llm http://localhost:8082/v1 --llm-model qwen2.5-7b-instruct
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

import app.agent.graph as graph  # noqa: E402
from app.config import Settings  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.evaluate import EVAL, EVAL_TODAY, load  # noqa: E402
from scripts.generate_sample_corpus import DEFAULT_OUT, generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402

SOURCES = {"dev": ("dev", "calc_dev"), "test": ("test", "calc_test")}
SEED = 7
_QUESTION_WORD = re.compile(r"^(Who|Whom|Whose|What|When|Where|Which|Why|How|Is|Are|Was|Were|Can|Could|Do|Does|"
                            r"Did|Should|Will|Would|May|Must|Has|Have)\b")


def join(first: str, second: str) -> str:
    second = second.strip()
    if _QUESTION_WORD.match(second):  # "What ..." -> "what ...", but "PTO ..." stays
        second = second[0].lower() + second[1:]
    return f"{first.strip().rstrip('?.')}, and {second.rstrip('?.')}?"


def pairs(split: str) -> list[dict]:
    items = [i for i in load("golden_qa.jsonl")
             if i["split"] in SOURCES[split] and i["expect"] == "answer" and i.get("kind") != "scanned"]
    rng = random.Random(SEED)
    out = []
    for user in sorted({i["user"] for i in items}):
        mine = [i for i in items if i["user"] == user]
        rng.shuffle(mine)
        for a, b in zip(mine[0::2], mine[1::2], strict=False):
            out.append({"id": f"{a['id']}+{b['id']}", "split": split, "user": user,
                        "question": join(a["question"], b["question"]), "parts": [a, b]})
    return out


def score(state: dict, pair: dict) -> dict:
    low = state.get("answer", "").lower()
    cited = {c.get("filename") for c in state.get("citations", [])}
    parts_ok = [all(k.lower() in low for k in p["keywords"]) for p in pair["parts"]]
    return {"correct": all(parts_ok), "parts_correct": sum(parts_ok),
            "cited": all(p["source"] in cited for p in pair["parts"])}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedder", default="fastembed", choices=["fastembed", "hash"])
    parser.add_argument("--splits", nargs="+", choices=list(SOURCES), default=["dev"])
    parser.add_argument("--out", type=Path, default=EVAL / "results" / "compound")
    parser.add_argument("--local-llm", default=None, help="an OpenAI-compatible local server, e.g. llama.cpp")
    parser.add_argument("--llm-model", default=None)
    parser.add_argument("--modes", nargs="+", choices=["whole", "split"], default=["whole", "split"])
    args = parser.parse_args()
    llm = {"llm_provider": "local", "local_llm_base_url": args.local_llm, "llm_model": args.llm_model} \
        if args.local_llm else {}

    tmp = Path(tempfile.mkdtemp(prefix="copilot-compound-"))
    settings = Settings(app_env="test", data_dir=tmp, sqlite_path=":memory:", embedding_provider=args.embedder,
                        answer_cache=False, translation=False, log_level="WARNING", **llm)
    services = build_services(settings)
    if services.agent.calculator is not None:
        services.agent.calculator.today = lambda: EVAL_TODAY
    if not (DEFAULT_OUT / "manifest.json").exists():
        generate(DEFAULT_OUT)
    ingest_manifest(services, DEFAULT_OUT)
    principals = {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}

    split_question = graph.split_question
    rows, summary = [], {}
    for split in args.splits:
        cases = pairs(split)
        for mode in args.modes:
            graph.split_question = split_question if mode == "split" else (lambda q: [])
            for case in cases:
                state = services.agent.invoke(principals[case["user"]], case["question"])
                retrieve = next((s for s in state.get("trace", []) if s["node"] == "retrieve"), {})
                gen_step = next((s for s in state.get("trace", []) if s["node"] == "generate"), {})
                replaced = sum(e["type"] == "llm_answer_replaced" for e in state.get("events", []))
                rows.append({"id": case["id"], "split": split, "mode": mode, "user": case["user"],
                             "question": case["question"], "answer": state.get("answer", ""),
                             "was_split": "parts" in retrieve,
                             "part_modes": [p["mode"] for p in gen_step.get("parts", [])],
                             "llm_answers_replaced": replaced, **score(state, case)})
        graph.split_question = split_question
        for mode in args.modes:
            mine = [r for r in rows if r["split"] == split and r["mode"] == mode]
            n = len(mine)
            summary.setdefault(split, {})[mode] = {
                "pairs": n,
                "both_parts_correct": round(sum(r["correct"] for r in mine) / n, 3),
                "parts_correct": round(sum(r["parts_correct"] for r in mine) / (2 * n), 3),
                "both_sources_cited": round(sum(r["cited"] for r in mine) / n, 3),
                "split": sum(r["was_split"] for r in mine),
            }

    args.out.mkdir(parents=True, exist_ok=True)
    tag = "_".join(args.splits) + ("_local_llm" if llm else "")
    (args.out / f"{tag}.json").write_text(json.dumps({"embedder": args.embedder, "seed": SEED,
                                                       "llm": args.llm_model if llm else None,
                                                       "summary": summary, "rows": rows}, indent=2))
    lines = [f"# Compound questions ({args.embedder}, {'local LLM' if llm else 'offline'})", "",
             "Two golden questions of the same user joined as one; correct = the key facts of both.", "",
             "| split | mode | pairs | both parts correct | parts correct | both sources cited | split |",
             "|---|---|---|---|---|---|---|"]
    for split, modes in summary.items():
        for mode, m in modes.items():
            lines.append(f"| {split} | {mode} | {m['pairs']} | {m['both_parts_correct']:.0%} | "
                         f"{m['parts_correct']:.0%} | {m['both_sources_cited']:.0%} | {m['split']} |")
    (args.out / f"{tag}.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
