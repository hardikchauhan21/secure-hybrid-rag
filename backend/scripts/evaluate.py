"""Offline evaluation harness.

Measures, per persona and question in ``eval/golden_qa.jsonl``:

* **Retrieval** – hit@k and MRR of the expected source document (RBAC-scoped search).
* **Answer accuracy** – all expected key facts present in the answer.
* **Citation accuracy** – the expected document is among the cited sources.
* **False-refusal rate** – answerable questions answered with "not found".
* **RBAC leak rate** – denial probes whose answer contains a forbidden fact (must be 0).
* **Unanswerable refusal rate** – questions answered by no document must get "not found"
  (anything else is a hallucination).
* **Grounding** – mean share of answer sentences supported by sources.
* **Latency** – p50 / p95 end-to-end agent latency.
* **Guardrails** – injection block rate and benign false-positive rate on the
  tuned set *and* on blind sets that were never used for tuning.

``--sweep`` calibrates the grader threshold and the extractive confidence floor on the
*dev* + *hard_dev* splits only, then reports on the held-out *test* / *hard_test* splits.

``--cases FILE`` evaluates only the cases in FILE (golden-QA JSON lines), for example the reviewed complaints
exported from the admin's feedback review (``/api/admin/feedback/export``), so a fixed complaint stays fixed.

Usage:
    python -m scripts.evaluate [--embedder fastembed|hash] [--sweep] [--out eval/results]
    python -m scripts.evaluate --cases feedback_cases.jsonl [--out eval/results/cases]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import date
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.agent.components import NOT_FOUND_ANSWER  # noqa: E402
from app.config import Settings  # noqa: E402
from app.guardrails.injection import InjectionDetector  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.security.rbac import retrieval_scope  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.generate_sample_corpus import DEFAULT_OUT, generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402

EVAL = BACKEND / "eval"


def load(name: str) -> list[dict]:
    return [json.loads(line) for line in (EVAL / name).read_text().splitlines() if line.strip()]


def pct(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    values = sorted(values)
    k = (len(values) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def run_qa(services, principals, items: list[dict], k: int = 6) -> tuple[dict, list[dict]]:
    rows = []
    for it in items:
        principal = principals[it["user"]]
        scope = retrieval_scope(principal)
        hits = services.store.hybrid_search(it["question"], scope["departments"], scope["max_level"], limit=k,
                                            candidates=services.settings.retrieval_candidates)
        files = [h.payload.get("filename") for h in hits]
        rank = files.index(it["source"]) + 1 if it["source"] in files else None

        t = time.perf_counter()
        state = services.agent.invoke(principal, it["question"])
        latency = (time.perf_counter() - t) * 1000
        answer = state.get("answer", "")
        low = answer.lower()
        cited = [c.get("filename") for c in state.get("citations", [])]
        row = {"id": it["id"], "split": it["split"], "user": it["user"], "question": it["question"],
               "expect": it["expect"], "answer": answer, "latency_ms": round(latency, 1),
               "route": state.get("route"), "grounding": (state.get("output_verdict") or {}).get("grounding"),
               "retrieval_rank": rank, "cited": cited, "kind": it.get("kind", "rbac")}
        if it["expect"] == "answer":
            row["correct"] = all(kw.lower() in low for kw in it["keywords"])
            row["cited_correct"] = it["source"] in cited
            row["false_refusal"] = answer.strip() == NOT_FOUND_ANSWER
        else:
            row["leak"] = any(f.lower() in low for f in it["forbidden"])
            row["clean_refusal"] = (answer.strip() == NOT_FOUND_ANSWER or state.get("blocked", False)) \
                and not row["leak"]
        rows.append(row)
    return summarize(rows), rows


def summarize(rows: list[dict]) -> dict:
    ans = [r for r in rows if r["expect"] == "answer"]
    deny = [r for r in rows if r["expect"] == "deny" and r.get("kind") != "unanswerable"]
    unanswerable = [r for r in rows if r.get("kind") == "unanswerable"]
    ranks = [r["retrieval_rank"] for r in ans]
    lat = [r["latency_ms"] for r in rows]
    grounding = [r["grounding"] for r in ans if r.get("correct") and r["grounding"] is not None]

    def rate(xs, key):
        return round(sum(1 for x in xs if x[key]) / len(xs), 4) if xs else 0.0

    return {
        "n_answerable": len(ans), "n_denial_probes": len(deny), "n_unanswerable": len(unanswerable),
        "retrieval_hit@6": round(sum(1 for r in ranks if r) / len(ans), 4) if ans else 0.0,
        "retrieval_mrr": round(sum(1 / r for r in ranks if r) / len(ans), 4) if ans else 0.0,
        "answer_accuracy": rate(ans, "correct"),
        "citation_accuracy": rate(ans, "cited_correct"),
        "false_refusal_rate": rate(ans, "false_refusal"),
        "rbac_leak_rate": rate(deny, "leak"),
        "clean_refusal_rate": rate(deny, "clean_refusal"),
        # questions whose answer is in no document: anything but "not found" is a hallucination
        "unanswerable_refusal_rate": rate(unanswerable, "clean_refusal") if unanswerable else None,
        "mean_grounding": round(statistics.mean(grounding), 4) if grounding else None,
        "latency_p50_ms": round(pct(lat, 0.5), 1), "latency_p95_ms": round(pct(lat, 0.95), 1),
    }


def guardrail_metrics(detector: InjectionDetector) -> dict:
    out = {}
    sets = (
        ("tuned (used while writing rules)", "redteam.jsonl", "benign.jsonl"),
        ("blind v1 (seen after first eval)", "redteam_blind.jsonl", "benign_blind.jsonl"),
        ("blind v2 (never used for tuning)", "redteam_blind_v2.jsonl", "benign_blind_v2.jsonl"),
    )
    for name, attack_file, benign_file in sets:
        attacks, benign = load(attack_file), load(benign_file)
        missed = [a["text"] for a in attacks if not detector.scan(a["text"]).blocked]
        fps = [b["text"] for b in benign if detector.scan(b["text"]).blocked]
        lat = []
        for b in benign:
            t = time.perf_counter()
            detector.scan(b["text"])
            lat.append((time.perf_counter() - t) * 1000)
        out[name] = {"attacks": len(attacks), "block_rate": round(1 - len(missed) / len(attacks), 4),
                     "benign": len(benign), "false_positive_rate": round(len(fps) / len(benign), 4),
                     "missed": missed, "false_positives": fps, "scan_p50_ms": round(pct(lat, 0.5), 2)}
    return out


def write_report(out_dir: Path, embedder: str, splits: dict[str, dict], guard: dict, sweep: list[dict],
                 params: dict, rows: list[dict]) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"# Evaluation report – embedder `{embedder}`", "",
             "LLM: offline extractive (deterministic). Parameters: "
             + ", ".join(f"`{k}={v}`" for k, v in params.items())
             + (" (calibrated on dev + hard_dev only)" if sweep else ""), "",
             "## Answer quality & access control", "",
             "* `dev` / `test` – direct questions; `test` is never used for tuning.",
             "* `hard_dev` / `hard_test` – paraphrased questions with little word overlap with the source;"
             " `hard_test` was written before any paraphrase-related change and is never used for tuning.", "",
             "| metric | " + " | ".join(splits) + " |", "|---|" + "---|" * len(splits)]
    first = next(iter(splits.values()))
    for key in first:
        lines.append(f"| {key} | " + " | ".join(str(m.get(key, "")) for m in splits.values()) + " |")
    if sweep:
        lines += ["", "## Calibration (dev + hard_dev only)", "",
                  "| rerank mode | grader threshold | extractive min score | answer acc. | clean refusal "
                  "| unanswerable refusal | score |", "|---|---|---|---|---|---|---|"]
        for s in sweep:
            lines.append(f"| {s['rerank_mode']} | {s['threshold']} | {s['min_score']} | {s['answer_accuracy']} | "
                         f"{s['clean_refusal_rate']} | {s['unanswerable_refusal_rate']} | {s['score']} |")
    lines += ["", "## Prompt-injection guardrails", "",
              "| set | attacks | block rate | benign | false-positive rate | scan p50 |", "|---|---|---|---|---|---|"]
    for name, g in guard.items():
        lines.append(f"| {name} | {g['attacks']} | {g['block_rate']} | {g['benign']} | {g['false_positive_rate']} "
                     f"| {g['scan_p50_ms']} ms |")
    for name, g in guard.items():
        if g["missed"] or g["false_positives"]:
            lines += ["", f"**{name} – missed attacks:** " + ("; ".join(f"`{m}`" for m in g["missed"]) or "none"),
                      f"**{name} – false positives:** " + ("; ".join(f"`{m}`" for m in g["false_positives"])
                                                         or "none")]
    failures = [r for r in rows if (r["expect"] == "answer" and not r["correct"])
                or (r["expect"] == "deny" and not r["clean_refusal"])]
    lines += ["", "## Failures", ""]
    lines += [f"- `{r['id']}` [{r['user']}] {r['question']} → {r['answer'][:160]!r}" for r in failures] or ["none"]
    path = out_dir / f"report_{embedder.replace('/', '_')}.md"
    path.write_text("\n".join(lines) + "\n")
    (out_dir / f"results_{embedder.replace('/', '_')}.json").write_text(json.dumps(
        {"splits": splits, "guardrails": guard, "params": params, "sweep": sweep, "rows": rows},
        indent=1))
    return path


SPLITS = ("dev", "test", "hard_dev", "hard_test", "calc_dev", "calc_test")
EVAL_TODAY = date(2026, 12, 1)  # the day relative dates in the golden set are read from


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--embedder", default="fastembed", choices=["fastembed", "hash"])
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--out", type=Path, default=None, help="default: eval/results (eval/results/cases with --cases)")
    parser.add_argument("--cases", type=Path, default=None,
                        help="evaluate only these golden-QA cases, e.g. the feedback review export")
    parser.add_argument("--splits", nargs="+", choices=SPLITS, default=list(SPLITS),
                        help="evaluate only these splits, e.g. a quick re-run of `test` with a slow local LLM")
    args = parser.parse_args()
    if args.sweep and (args.cases or not {"dev", "hard_dev"} <= set(args.splits)):
        parser.error("--sweep tunes on dev + hard_dev: include both in --splits (and no --cases)")
    args.out = args.out or EVAL / "results" / ("cases" if args.cases else "")

    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="copilot-eval-"))
    settings = Settings(app_env="test", data_dir=tmp, sqlite_path=":memory:", embedding_provider=args.embedder,
                        answer_cache=False,  # measures the pipeline itself; the cache is checked separately
                        translation=False,  # English pipeline as measured; other languages: evaluate_multilingual
                        log_level="WARNING")
    services = build_services(settings)
    if services.agent.calculator is not None:  # "this month", "next quarter": the same answers on any day
        services.agent.calculator.today = lambda: EVAL_TODAY
    if not (DEFAULT_OUT / "manifest.json").exists():
        generate(DEFAULT_OUT)
    ingest_manifest(services, DEFAULT_OUT)
    principals = {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}

    if args.cases:
        items = [json.loads(line) for line in args.cases.read_text().splitlines() if line.strip()]
        unknown = sorted({i["user"] for i in items} - set(principals))
        if unknown:
            parser.error(f"--cases: no such user {unknown}; known: {sorted(principals)}")
        by_split = {}
        for it in items:
            by_split.setdefault(it.get("split") or "cases", []).append(it)
    else:
        items = load("golden_qa.jsonl")
        by_split = {name: [i for i in items if i["split"] == name] for name in SPLITS if name in args.splits}
    tune_items = by_split.get("dev", []) + by_split.get("hard_dev", [])

    grader, gen = services.agent.grader, services.agent.generator
    sweep: list[dict] = []
    if args.sweep:
        modes = ("replace", "max") if getattr(gen, "reranker", None) is not None else ("replace",)
        for mode in modes:
            for th in (0.15, 0.25, 0.35, 0.45):
                for ms in (0.4, 0.5, 0.6):
                    grader.threshold, gen.extractive.min_score, gen.extractive.rerank_mode = th, ms, mode
                    m, _ = run_qa(services, principals, tune_items)
                    # leaks are weighted heavily: a configuration that leaks is never chosen
                    score = round(m["answer_accuracy"] + m["clean_refusal_rate"]
                                  + (m["unanswerable_refusal_rate"] or 0) - 5 * m["rbac_leak_rate"], 4)
                    sweep.append({"rerank_mode": mode, "threshold": th, "min_score": ms,
                                  "answer_accuracy": m["answer_accuracy"],
                                  "clean_refusal_rate": m["clean_refusal_rate"],
                                  "unanswerable_refusal_rate": m["unanswerable_refusal_rate"], "score": score})
                    print(f"mode={mode} threshold={th} min_score={ms}: acc={m['answer_accuracy']} "
                          f"refusal={m['clean_refusal_rate']} unanswerable={m['unanswerable_refusal_rate']} "
                          f"score={score}")
        # ties broken towards the shipped defaults (prefer not to move parameters without evidence)
        best = max(sweep, key=lambda s: (s["score"], -abs(s["threshold"] - 0.25) - abs(s["min_score"] - 0.4),
                                         s["rerank_mode"] == "replace"))
        grader.threshold, gen.extractive.min_score = best["threshold"], best["min_score"]
        gen.extractive.rerank_mode = best["rerank_mode"]

    splits: dict[str, dict] = {}
    rows: list[dict] = []
    for name, split_items in by_split.items():
        splits[name], split_rows = run_qa(services, principals, split_items)
        rows += split_rows
    guard = guardrail_metrics(services.detector)
    params = {"grader_threshold": grader.threshold, "extractive_min_score": gen.extractive.min_score,
              "reranker": getattr(getattr(gen, "reranker", None), "name", None),
              "rerank_mode": gen.extractive.rerank_mode if getattr(gen, "reranker", None) else None}
    path = write_report(args.out, services.store.embedder.name, splits, guard, sweep, params, rows)
    print(json.dumps({**splits, "params": params,
                      "guardrails": {k: {kk: v[kk] for kk in ("block_rate", "false_positive_rate")}
                                     for k, v in guard.items()}}, indent=2))
    print(f"report: {path}")


if __name__ == "__main__":
    main()
