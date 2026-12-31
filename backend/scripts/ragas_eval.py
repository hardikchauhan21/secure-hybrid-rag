"""LLM-judged evaluation with Ragas (optional; needs an LLM).

Runs the full agent with a real LLM (``LLM_PROVIDER=local|groq|openai``) on the answerable
golden questions and scores the answers with Ragas:

* **faithfulness** – are the answer's claims supported by the retrieved contexts?
* **answer relevancy** – does the answer address the question? (embeddings: local bge model)
* **context precision** – are the relevant contexts ranked first?

The judge uses the same provider as the agent (``RAGAS_JUDGE_MODEL`` to override).
Keyword answer accuracy from ``scripts/evaluate.py`` is reported alongside as a cheap,
deterministic cross-check of the LLM judge.

A small local judge (1-3B parameters) is free but noisy: read its scores as a smoke test of
the pipeline, not as a quality measurement.

Usage:
    pip install -r requirements-eval.txt
    LLM_PROVIDER=local LOCAL_LLM_BASE_URL=http://127.0.0.1:11434/v1 python -m scripts.ragas_eval --limit 8
    LLM_PROVIDER=groq GROQ_API_KEY=... python -m scripts.ragas_eval [--split test] [--limit 20]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

# Ragas sends usage analytics to its vendor by default; an internal evaluation should not phone home.
os.environ.setdefault("RAGAS_DO_NOT_TRACK", "true")

from app.config import Settings  # noqa: E402
from app.llm.client import DEFAULT_MODELS  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.evaluate import EVAL, load  # noqa: E402
from scripts.generate_sample_corpus import DEFAULT_OUT, generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402


def _judge(settings: Settings):
    from langchain_openai import ChatOpenAI
    from ragas.llms import LangchainLLMWrapper

    if settings.llm_provider == "groq":
        key, base = settings.groq_api_key, settings.groq_base_url
    elif settings.llm_provider == "local":
        # the OpenAI SDK insists on a key string; keyless local servers ignore it
        key, base = settings.local_llm_api_key or "local-no-key", settings.local_llm_base_url
    else:
        key, base = settings.openai_api_key, settings.openai_base_url
    model = os.environ.get("RAGAS_JUDGE_MODEL") or settings.llm_model or DEFAULT_MODELS[settings.llm_provider][0]
    return LangchainLLMWrapper(ChatOpenAI(model=model, api_key=key, base_url=base, temperature=0))


def _embeddings(embedder):
    from ragas.embeddings.base import BaseRagasEmbeddings

    class LocalEmbeddings(BaseRagasEmbeddings):
        """Adapter so Ragas reuses the copilot's own (local) embedding model – no extra API calls."""

        def embed_query(self, text: str) -> list[float]:
            return list(map(float, embedder.embed_query(text)))

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return [list(map(float, v)) for v in embedder.embed_documents(texts)]

        async def aembed_query(self, text: str) -> list[float]:
            return await asyncio.to_thread(self.embed_query, text)

        async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
            return await asyncio.to_thread(self.embed_documents, texts)

    return LocalEmbeddings()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--split", default="test", choices=["dev", "test", "hard_dev", "hard_test", "all"])
    parser.add_argument("--limit", type=int, default=0, help="evaluate at most N questions (0 = all)")
    parser.add_argument("--out", type=Path, default=EVAL / "results")
    args = parser.parse_args()

    try:
        from ragas import EvaluationDataset, evaluate
        from ragas.metrics import Faithfulness, LLMContextPrecisionWithoutReference, ResponseRelevancy
        from ragas.run_config import RunConfig
    except ImportError:
        sys.exit("Ragas is not installed: pip install -r requirements-eval.txt")

    tmp = Path(tempfile.mkdtemp(prefix="copilot-ragas-"))
    settings = Settings(app_env="test", data_dir=tmp, sqlite_path=":memory:", log_level="WARNING")
    if settings.llm_provider == "offline":
        sys.exit("Ragas needs an LLM judge: set LLM_PROVIDER=local (free) or groq|openai with its API key.")
    services = build_services(settings)
    if not (DEFAULT_OUT / "manifest.json").exists():
        generate(DEFAULT_OUT)
    ingest_manifest(services, DEFAULT_OUT)
    principals = {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}

    items = [i for i in load("golden_qa.jsonl") if i["expect"] == "answer"
             and (args.split == "all" or i["split"] == args.split)]
    if args.limit:
        items = items[: args.limit]

    samples, keyword_hits = [], 0
    for it in items:
        state = services.agent.invoke(principals[it["user"]], it["question"])
        answer = state.get("answer", "")
        keyword_hits += all(k.lower() in answer.lower() for k in it["keywords"])
        samples.append({"user_input": it["question"], "response": answer,
                        "retrieved_contexts": [c.text for c in state.get("chunks", [])] or [""]})
        print(f"{it['id']}: {answer[:100]!r}")

    result = evaluate(
        EvaluationDataset.from_list(samples),
        metrics=[Faithfulness(), ResponseRelevancy(), LLMContextPrecisionWithoutReference()],
        llm=_judge(settings),
        embeddings=_embeddings(services.store.embedder),
        # a local server answers one request at a time: fewer parallel calls, more patience per call
        run_config=RunConfig(max_workers=int(os.environ.get("RAGAS_MAX_WORKERS", "16")),
                             timeout=int(os.environ.get("RAGAS_TIMEOUT_SECONDS", "180"))),
    )
    frame = result.to_pandas()
    summary: dict = {}
    for col in frame.columns:
        if frame[col].dtype.kind == "f":
            # a judge that returns unparseable output leaves NaN: report how many samples were really scored
            scored = int(frame[col].notna().sum())
            summary[col] = round(float(frame[col].mean()), 4) if scored else None
            summary[f"{col}_scored"] = scored
    summary["keyword_answer_accuracy"] = round(keyword_hits / len(items), 4) if items else 0.0
    summary["n"] = len(items)
    args.out.mkdir(parents=True, exist_ok=True)
    path = args.out / f"ragas_{settings.llm_provider}_{args.split}.json"
    path.write_text(json.dumps({"summary": summary, "rows": frame.to_dict(orient="records")}, indent=1, default=str))
    print(json.dumps(summary, indent=2))
    print(f"saved: {path}")


if __name__ == "__main__":
    main()
