"""Two checks of the answer cache, with the real embedder.

1. **Matching**: labelled question pairs (``eval/cache_pairs.jsonl``): rewordings that should reuse an answer and
   look-alike questions that must not (above / below, Q2 / Q3, Acme / Initech, "not"). Reports how many rewordings
   match and how many look-alikes would wrongly match, for the strict rule and for embedding similarity alone.
2. **Equivalence and permissions**: every golden question, as written and reworded four ways, against a service with
   the cache on. A reused answer must be the answer computed without the cache, and no citation may come from a
   document the asker can't read.
3. **Mid-conversation**: every golden question asked again after the same user's previous question and answer.
   A follow-up is looked up as its standalone question; a reused answer must equal the one computed without the
   cache for the same conversation.

Usage::

    python -m scripts.answer_cache_check
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import numpy as np

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.cache_match import same_question  # noqa: E402
from app.config import Settings  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.security.rbac import can_read  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.generate_sample_corpus import generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402
from scripts.load_test import REWORDINGS  # noqa: E402

OUT = BACKEND / "eval" / "results" / "answer_cache" / "check.json"


def matching(embedder, threshold: float) -> dict:
    pairs = [json.loads(line) for line in (BACKEND / "eval" / "cache_pairs.jsonl").read_text().splitlines() if line]
    texts = sorted({p[k] for p in pairs for k in ("a", "b")})
    vecs = {t: np.asarray(v) / np.linalg.norm(v) for t, v in zip(texts, embedder.embed_documents(texts), strict=True)}
    out = {"rewordings": sum(p["same"] for p in pairs), "look_alikes": sum(not p["same"] for p in pairs),
           "strict": {"matched": 0, "false_matches": 0}, "embedding_only": {"matched": 0, "false_matches": 0},
           "missed": [], "false_matches": []}
    for p in pairs:
        sim = float(vecs[p["a"]] @ vecs[p["b"]])
        strict = same_question(p["a"], p["b"], sim, min_similarity=threshold)[0]
        for name, hit in (("strict", strict), ("embedding_only", sim >= threshold)):
            out[name]["matched" if p["same"] else "false_matches"] += hit and 1
        if p["same"] and not strict:
            out["missed"].append([p["a"], p["b"], round(sim, 3)])
        if strict and not p["same"]:
            out["false_matches"].append([p["a"], p["b"], round(sim, 3)])
    return out


def equivalence() -> dict:
    corpus = Path(tempfile.mkdtemp(prefix="cache-check-"))
    generate(corpus)

    def service(cache: bool):
        s = build_services(Settings(app_env="test", data_dir=Path(tempfile.mkdtemp()), sqlite_path=":memory:",
                                    answer_cache=cache, sync_scheduler=False, retention_scheduler=False,
                                    log_level="WARNING"))
        ingest_manifest(s, corpus)
        return s

    off, on = service(False), service(True)
    items = [json.loads(line) for line in (BACKEND / "eval" / "golden_qa.jsonl").read_text().splitlines() if line]
    stats = {"golden_questions": len(items), "asked": 0, "reused": 0, "stored": 0, "different_answers": [],
             "unreadable_citations": [], "mid_conversation": {"asked": 0, "reused": 0, "stored": 0}}
    previous: dict[str, list[dict]] = {}
    for it in items:
        base = off.agent.invoke(principal_from_user(off.db.get_user_by_email(f"{it['user']}@helix.example")),
                                it["question"], allow_web=False)
        principal = principal_from_user(on.db.get_user_by_email(f"{it['user']}@helix.example"))
        for q in [it["question"], *(f(it["question"]) for f in REWORDINGS)]:
            r = on.agent.invoke(principal, q, allow_web=False)
            status = (r.get("cache") or {}).get("status")
            stats["asked"] += 1
            stats["reused"] += status == "hit"
            stats["stored"] += status == "stored"
            if status == "hit" and r["answer"] != base["answer"]:
                stats["different_answers"].append([it["id"], q])
            stats["unreadable_citations"] += [[it["id"], q, c["doc_id"]] for c in r.get("citations") or []
                                              if c.get("source_type") == "internal"
                                              and not can_read(principal, c["department"], c["classification"])]
        # the same question later in a conversation, after this user's previous question
        history = previous.get(it["user"]) or [{"role": "user", "content": "Hi"},
                                               {"role": "assistant", "content": "Hello! How can I help?"}]
        base_f = off.agent.invoke(principal_from_user(off.db.get_user_by_email(f"{it['user']}@helix.example")),
                                  it["question"], allow_web=False, history=history)
        r = on.agent.invoke(principal, it["question"], allow_web=False, history=history)
        status = (r.get("cache") or {}).get("status")
        mid = stats["mid_conversation"]
        mid["asked"] += 1
        mid["reused"] += status == "hit"
        mid["stored"] += status == "stored"
        if status == "hit" and r["answer"] != base_f["answer"]:
            stats["different_answers"].append([it["id"], it["question"], "mid-conversation"])
        stats["unreadable_citations"] += [[it["id"], it["question"], c["doc_id"]] for c in r.get("citations") or []
                                          if c.get("source_type") == "internal"
                                          and not can_read(principal, c["department"], c["classification"])]
        previous[it["user"]] = [{"role": "user", "content": it["question"]},
                                {"role": "assistant", "content": base["answer"]}]
    return stats


def main() -> None:
    settings = Settings(app_env="test", sqlite_path=":memory:")
    from app.retrieval.embeddings import build_embedder

    embedder = build_embedder(settings.embedding_provider, settings.embedding_model)
    report = {"embedder": embedder.name, "min_similarity": settings.answer_cache_min_similarity,
              "matching": matching(embedder, settings.answer_cache_min_similarity), "equivalence": equivalence()}
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=2) + "\n")
    m, e = report["matching"], report["equivalence"]
    print(f"rewordings matched {m['strict']['matched']}/{m['rewordings']}, look-alikes wrongly matched "
          f"{m['strict']['false_matches']}/{m['look_alikes']} (embedding alone: {m['embedding_only']['matched']}"
          f"/{m['rewordings']} and {m['embedding_only']['false_matches']}/{m['look_alikes']})")
    print(f"golden set: {e['asked']} asked, {e['reused']} reused, {len(e['different_answers'])} different, "
          f"{len(e['unreadable_citations'])} unreadable citations")
    mid = e["mid_conversation"]
    print(f"mid-conversation: {mid['asked']} asked, {mid['reused']} reused, {mid['stored']} stored")
    if e["different_answers"] or e["unreadable_citations"] or m["strict"]["false_matches"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
