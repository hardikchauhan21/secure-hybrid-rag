"""Scale test: the demo corpus mixed into thousands of real public documents.

Measures what the 16-document demo corpus cannot show:

* ingest throughput (documents and chunks per second, end to end: parse, chunk, scan, embed, index);
* retrieval latency over a large index with the RBAC pre-filter applied (p50/p95/p99);
* the permission invariant at scale: every single hit is re-checked with ``can_read``;
* whether answers survive thousands of look-alike distractors (the golden QA set, rerun);
* how often the indirect-injection scanner flags ordinary real-world text (false quarantines).

Distractors are spread over all six departments and four classification levels, so they compete
for every user's queries. They are downloaded separately and never committed:

* EDGAR-CORPUS (Apache-2.0): SEC 10-K annual reports, split into one document per section::

    curl -L -r 0-31999999 -o edgar.jsonl \\
      https://huggingface.co/datasets/eloukas/edgar-corpus/resolve/main/2020/test.jsonl

* FiQA from BEIR (CC-BY-SA-4.0): short financial forum answers::

    curl -L -o fiqa.parquet \\
      https://huggingface.co/datasets/BeIR/fiqa/resolve/main/corpus/corpus-00000-of-00001.parquet

Usage::

    python -m scripts.scale_test --edgar edgar.jsonl --fiqa fiqa.parquet --fiqa-docs 10000 \\
        --qdrant-url http://127.0.0.1:6333 --collection scale_test --out eval/results/scale
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.config import Settings  # noqa: E402
from app.ingestion.parsers import UnsupportedDocument  # noqa: E402
from app.ingestion.pipeline import DuplicateDocument  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.security.rbac import DEPARTMENTS, can_read, retrieval_scope  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.evaluate import load, pct, run_qa  # noqa: E402
from scripts.generate_sample_corpus import DEFAULT_OUT, generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402

EDGAR_SECTIONS = {
    "section_1": "Business",
    "section_1A": "Risk Factors",
    "section_2": "Properties",
    "section_7": "Management's Discussion and Analysis",
    "section_9A": "Controls and Procedures",
}
# share of distractors per classification level (percent)
CLASSIFICATION_MIX = (("public", 20), ("internal", 50), ("confidential", 20), ("restricted", 10))
DISTRACTOR_PREFIXES = ("edgar_", "fiqa_")


def assign(name: str) -> tuple[str, str]:
    """Deterministic department and classification for a distractor document."""
    h = int(hashlib.sha256(name.encode()).hexdigest(), 16)
    department = DEPARTMENTS[h % len(DEPARTMENTS)]
    r, acc = (h // 1009) % 100, 0
    for label, share in CLASSIFICATION_MIX:
        acc += share
        if r < acc:
            return department, label
    return department, "internal"


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    cut = text.rfind("\n", 0, max_chars)
    return text[: cut if cut > max_chars // 2 else max_chars]


def edgar_docs(path: Path, max_chars: int, max_filings: int | None = None) -> Iterator[tuple[str, bytes]]:
    with path.open(encoding="utf-8") as fh:
        for n, line in enumerate(fh):
            if max_filings is not None and n >= max_filings:
                return
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:  # a ranged download ends mid-record
                continue
            for key, name in EDGAR_SECTIONS.items():
                text = (rec.get(key) or "").strip()
                if len(text) < 1500:
                    continue
                body = _truncate(text, max_chars)
                yield (f"edgar_{rec['cik']}_{rec['year']}_{key}.md",
                       f"# 10-K {rec['year']} (CIK {rec['cik']}): {name}\n\n{body}\n".encode())


def fiqa_docs(path: Path, limit: int) -> Iterator[tuple[str, bytes]]:
    import pyarrow.parquet as pq

    table = pq.read_table(path, columns=["_id", "text"])
    produced = 0
    for rid, text in zip(table.column("_id").to_pylist(), table.column("text").to_pylist(), strict=True):
        if produced >= limit:
            return
        if not text or len(text) < 200:
            continue
        produced += 1
        yield f"fiqa_{rid}.md", f"# Finance forum answer {rid}\n\n{text.strip()}\n".encode()


def ingest_stream(services, docs: Iterator[tuple[str, bytes]], label: str) -> dict:
    stats = {"docs": 0, "chunks": 0, "flagged_chunks": 0, "flagged_docs": [], "duplicates": 0, "errors": 0}
    per_doc_ms: list[float] = []
    t0 = time.perf_counter()
    for name, data in docs:
        department, classification = assign(name)
        t = time.perf_counter()
        try:
            res = services.ingestion.ingest(name, data, department=department, classification=classification,
                                            uploaded_by="scale-test")
        except DuplicateDocument:
            stats["duplicates"] += 1
            continue
        except (UnsupportedDocument, ValueError) as exc:
            stats["errors"] += 1
            logging.warning("skipped %s: %s", name, exc)
            continue
        per_doc_ms.append((time.perf_counter() - t) * 1000)
        stats["docs"] += 1
        stats["chunks"] += res.num_chunks
        if res.flagged_chunks:
            stats["flagged_chunks"] += res.flagged_chunks
            stats["flagged_docs"].append(name)
        if stats["docs"] % 500 == 0:
            rate = stats["chunks"] / (time.perf_counter() - t0)
            print(f"  {label}: {stats['docs']} docs, {stats['chunks']} chunks ({rate:.0f} chunks/s)", flush=True)
    seconds = time.perf_counter() - t0
    stats.update(seconds=round(seconds, 1), docs_per_s=round(stats["docs"] / seconds, 2) if seconds else 0,
                 chunks_per_s=round(stats["chunks"] / seconds, 1) if seconds else 0,
                 per_doc_ms_p50=round(pct(per_doc_ms, 0.5), 1), per_doc_ms_p95=round(pct(per_doc_ms, 0.95), 1))
    return stats


def flagged_examples(services, names: list[str], limit: int = 12) -> list[dict]:
    """Text of quarantined distractor chunks, for manual review of scanner false positives."""
    from qdrant_client import models as qm

    out: list[dict] = []
    for name in names[:limit]:
        points, _ = services.store.client.scroll(
            services.store.collection, limit=50, with_payload=True,
            scroll_filter=qm.Filter(must=[qm.FieldCondition(key="filename", match=qm.MatchValue(value=name))]))
        for p in points:
            if p.payload.get("injection_flag"):
                out.append({"filename": name, "text": p.payload.get("text", "")[:400]})
    return out


def wait_for_index(services, timeout_s: float = 900) -> dict:
    """Qdrant builds HNSW segments in the background; measure latency only on the finished index."""
    client, name = services.store.client, services.store.collection
    t0 = time.perf_counter()
    info = client.get_collection(name)
    while str(info.status).lower().endswith(("yellow", "grey")) and time.perf_counter() - t0 < timeout_s:
        time.sleep(2)
        info = client.get_collection(name)
    return {"status": str(info.status).split(".")[-1].lower(), "points": info.points_count,
            "indexed_vectors": info.indexed_vectors_count, "segments": info.segments_count,
            "waited_s": round(time.perf_counter() - t0, 1)}


def retrieval_benchmark(services, principals: dict, questions: list[str], repeats: int) -> dict:
    """Hybrid search latency per query (embedding the query included) and the RBAC invariant per hit."""
    latencies: list[float] = []
    hits = violations = distractor_hits = 0
    per_user: dict[str, list[float]] = {}
    for _ in range(repeats):
        for user, principal in principals.items():
            scope = retrieval_scope(principal)
            for q in questions:
                t = time.perf_counter()
                results = services.store.hybrid_search(q, scope["departments"], scope["max_level"], limit=6,
                                                       candidates=services.settings.retrieval_candidates)
                ms = (time.perf_counter() - t) * 1000
                latencies.append(ms)
                per_user.setdefault(user, []).append(ms)
                for r in results:
                    hits += 1
                    if not can_read(principal, r.payload["department"], r.payload["classification_level"]):
                        violations += 1
                    if str(r.payload.get("filename", "")).startswith(DISTRACTOR_PREFIXES):
                        distractor_hits += 1
    return {
        "queries": len(latencies), "hits_checked": hits, "rbac_violations": violations,
        "distractor_share_of_hits": round(distractor_hits / hits, 4) if hits else 0.0,
        "latency_ms": {"p50": round(pct(latencies, 0.5), 1), "p95": round(pct(latencies, 0.95), 1),
                       "p99": round(pct(latencies, 0.99), 1), "max": round(max(latencies), 1)},
        "p95_by_user_ms": {u: round(pct(v, 0.95), 1) for u, v in sorted(per_user.items())},
    }


def write_markdown(out: Path, report: dict, baseline: dict | None) -> None:
    ing, ret, corpus = report["ingest"], report["retrieval"], report["corpus"]
    size = (f"{corpus['documents']:,} documents, {corpus['chunks']:,} chunks (demo corpus + "
            f"{corpus['distractor_documents']:,} public distractors)" if corpus["documents"]
            else f"{corpus['chunks']:,} chunks (collection reused from an earlier run)")
    lines = [
        "# Scale test",
        "",
        f"Corpus: {size}. Machine: {report['machine']['cpus']} CPU cores, {report['machine']['platform']}. "
        f"Embeddings: {report['embedder']}, reranker: {report.get('reranker') or 'none'}, Qdrant server, "
        f"collection status {report['index']['status']}.",
    ]
    if ing:
        lines += [
            "",
            "## Ingestion (parse, chunk, injection scan, embed, index)",
            "",
            "| source | docs | chunks | seconds | docs/s | chunks/s | p95 per doc (ms) | quarantined chunks |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for key in ("demo", "edgar", "fiqa"):
            s = ing.get(key)
            if s:
                lines.append(f"| {key} | {s['docs']:,} | {s['chunks']:,} | {s['seconds']} | {s['docs_per_s']} | "
                             f"{s['chunks_per_s']} | {s['per_doc_ms_p95']} | {s['flagged_chunks']} |")
    lat = ret["latency_ms"]
    lines += [
        "",
        "## Retrieval with RBAC filters",
        "",
        f"{ret['queries']:,} hybrid searches (dense + BM25, RRF fusion, query embedding included) across all "
        f"6 demo users: p50 {lat['p50']} ms, p95 {lat['p95']} ms, p99 {lat['p99']} ms.",
        f"Every one of the {ret['hits_checked']:,} returned chunks was re-checked against the user's "
        f"permissions: **{ret['rbac_violations']} violations**. Distractors made up "
        f"{ret['distractor_share_of_hits']:.0%} of all hits.",
        "",
        "## Answer quality with thousands of distractors",
        "",
        "| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for split, m in report["qa"].items():
        base = (baseline or {}).get(split)
        delta = f" ({m['answer_accuracy'] - base['answer_accuracy']:+.2f})" if base else ""
        lines.append(f"| {split} | {m['answer_accuracy']:.2f}{delta} | {m['citation_accuracy']:.2f} | "
                     f"{m['retrieval_hit@6']:.2f} | {m['rbac_leak_rate']:.2f} | {m['clean_refusal_rate']:.2f} | "
                     f"{m['unanswerable_refusal_rate'] if m['unanswerable_refusal_rate'] is not None else '-'} | "
                     f"{m['latency_p95_ms']} |")
    if baseline:
        lines += ["", "Numbers in brackets: change against the demo corpus alone."]
    if report.get("regressions"):
        lines += ["", "Questions that regressed at scale:", ""]
        lines += [f"* `{r['id']}` ({r['user']}): {r['question']} → {r['answer'][:160]!r}" for r in report["regressions"]]
    (out / "scale_report.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--edgar", type=Path, help="EDGAR-CORPUS jsonl (ranged download is fine)")
    ap.add_argument("--fiqa", type=Path, help="BEIR FiQA corpus parquet")
    ap.add_argument("--fiqa-docs", type=int, default=10000)
    ap.add_argument("--edgar-max-chars", type=int, default=20000, help="cap per 10-K section")
    ap.add_argument("--edgar-filings", type=int, default=None, help="use only the first N filings")
    ap.add_argument("--qdrant-url", default=os.environ.get("QDRANT_URL", "http://127.0.0.1:6333"))
    ap.add_argument("--collection", default="scale_test")
    ap.add_argument("--embedder", default="fastembed", choices=["fastembed", "hash"])
    ap.add_argument("--repeats", type=int, default=3, help="passes over the queries for latency percentiles")
    ap.add_argument("--reuse", action="store_true", help="keep an existing collection (skip ingestion)")
    ap.add_argument("--reranker", default=None, help="cross-encoder model, e.g. Xenova/ms-marco-MiniLM-L-6-v2")
    ap.add_argument("--baseline", type=Path, default=None,
                    help="evaluate.py results on the demo corpus alone, with the same settings, to compare against")
    ap.add_argument("--out", type=Path, default=BACKEND / "eval" / "results" / "scale")
    ap.add_argument("--splits", nargs="+", default=["dev", "test", "hard_dev", "hard_test"],
                    help="golden QA splits to run (decide on the dev splits before running the held-out ones)")
    args = ap.parse_args()

    tmp = Path(tempfile.mkdtemp(prefix="copilot-scale-"))
    settings = Settings(app_env="test", data_dir=tmp, sqlite_path=tmp / "scale.db", embedding_provider=args.embedder,
                        qdrant_url=args.qdrant_url, qdrant_collection=args.collection, log_level="WARNING",
                        reranker_model=args.reranker)
    if not args.reuse:
        from qdrant_client import QdrantClient

        probe = QdrantClient(url=args.qdrant_url, timeout=30)
        if probe.collection_exists(args.collection):
            probe.delete_collection(args.collection)
    services = build_services(settings)
    principals = {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}

    ingest: dict[str, dict] = {}
    if not args.reuse:
        if not (DEFAULT_OUT / "manifest.json").exists():
            generate(DEFAULT_OUT)
        t = time.perf_counter()
        demo = ingest_manifest(services, DEFAULT_OUT)
        seconds = time.perf_counter() - t
        ingest["demo"] = {"docs": demo["ingested"], "chunks": demo["chunks"], "flagged_chunks": demo["flagged"],
                          "seconds": round(seconds, 1), "docs_per_s": round(demo["ingested"] / seconds, 2),
                          "chunks_per_s": round(demo["chunks"] / seconds, 1), "per_doc_ms_p95": None}
        if args.edgar:
            print("ingesting EDGAR 10-K sections ...", flush=True)
            ingest["edgar"] = ingest_stream(services, edgar_docs(args.edgar, args.edgar_max_chars, args.edgar_filings), "edgar")
        if args.fiqa:
            print("ingesting FiQA answers ...", flush=True)
            ingest["fiqa"] = ingest_stream(services, fiqa_docs(args.fiqa, args.fiqa_docs), "fiqa")

    print("waiting for the vector index to finish building ...", flush=True)
    index = wait_for_index(services)
    items = load("golden_qa.jsonl")
    print(f"retrieval benchmark over {len(items)} questions x {len(principals)} users x {args.repeats} ...",
          flush=True)
    retrieval = retrieval_benchmark(services, principals, [i["question"] for i in items], args.repeats)

    print("golden QA at scale ...", flush=True)
    qa, rows = {}, []
    for split in args.splits:
        qa[split], split_rows = run_qa(services, principals, [i for i in items if i["split"] == split])
        rows += split_rows

    baseline_file = args.baseline or (
        BACKEND / "eval" / "results" / f"results_{services.store.embedder.name.replace('/', '_')}.json")
    baseline, regressions = None, []
    if baseline_file.exists():
        base = json.loads(baseline_file.read_text())
        baseline = base["splits"]
        before = {r["id"]: r for r in base["rows"]}
        for r in rows:
            b = before.get(r["id"])
            if b and ((b.get("correct") and not r.get("correct")) or (not b.get("leak") and r.get("leak"))
                      or (b.get("clean_refusal") and not r.get("clean_refusal"))):
                regressions.append({k: r[k] for k in ("id", "user", "question", "answer", "cited")})

    distractor_docs = sum(ingest.get(k, {}).get("docs", 0) for k in ("edgar", "fiqa"))
    report = {
        "machine": {"cpus": os.cpu_count(), "platform": platform.platform(terse=True),
                    "python": platform.python_version()},
        "embedder": services.store.embedder.name,
        "reranker": args.reranker,
        # with --reuse the document registry (SQLite) is fresh, so the count comes from the first run
        "corpus": {"documents": len(services.db.list_documents()) or None, "chunks": index["points"],
                   "distractor_documents": distractor_docs},
        "ingest": {k: {kk: vv for kk, vv in v.items() if kk != "flagged_docs"} for k, v in ingest.items()},
        "quarantined_examples": flagged_examples(
            services, [n for k in ("edgar", "fiqa") for n in ingest.get(k, {}).get("flagged_docs", [])]),
        "index": index,
        "retrieval": retrieval,
        "qa": qa,
        "regressions": regressions,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "scale_report.json").write_text(json.dumps(report, indent=2))
    write_markdown(args.out, report, baseline)
    print((args.out / "scale_report.md").read_text())


if __name__ == "__main__":
    main()
