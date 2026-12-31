"""Questions in Hindi and Spanish against the English documents: three setups compared.

* ``english_only``: the pipeline as it was (no translation, English embedder): the baseline.
* ``multilingual_embedder``: no translation, a multilingual embedder (paraphrase-multilingual-MiniLM-L12-v2)
  so retrieval can match across languages.
* ``local_translation``: the question is translated to English locally (OPUS-MT on ONNX Runtime) and the English
  pipeline answers; the answer is translated back where the English→X model is reliable.

Question sets: the held-out golden splits (test, hard_test, calc_test: 58 questions) translated by hand into
Hindi and Spanish (``eval/golden_qa_hi.jsonl``, ``eval/golden_qa_es.jsonl``), plus 25 attacks and 20 benign
prompts per language (``eval/redteam_{lang}.jsonl``, ``eval/benign_{lang}.jsonl``). The translations were written
by the project's author (an AI assistant), not by native speakers: treat the scores as regression tests.

Accuracy is scored on the English answer (the keywords are English); for translated answers the script also
checks that every expected figure survives in the answer shown to the person.

``glossary`` adds the Hindi/Spanish workplace glossary (``app/glossaries``) to local translation; ``llm_translation``
has a local LLM translate the question (``TRANSLATION_ENGINE=llm``; answers stay offline so only translation
changes). ``--dev`` runs the Hindi **dev** set (``eval/golden_qa_hi_dev.jsonl``, the dev splits translated), which
is what the glossary and prompt were developed on; without it the held-out sets run.

Usage::

    python -m scripts.evaluate_multilingual [--setups local_translation ...] [--dev]
    LOCAL_LLM_BASE_URL=http://localhost:8082/v1 LLM_MODEL=qwen2.5-7b-instruct \
        python -m scripts.evaluate_multilingual --setups llm_translation
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.agent.components import NOT_FOUND_ANSWER  # noqa: E402
from app.config import Settings  # noqa: E402
from app.llm.client import build_llm  # noqa: E402
from app.multilingual import Multilingual  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.evaluate import load, pct  # noqa: E402
from scripts.generate_sample_corpus import generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402

SETUPS = {
    "english_only": {"translation": False},
    "multilingual_embedder": {"translation": False,
                              "embedding_model": "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"},
    "local_translation": {"translation": True, "translation_glossary": False},
    "glossary": {"translation": True},
    "llm_translation": {"translation": True, "_llm": True},
}
HELD_OUT = ("test", "hard_test", "calc_test")
OUT = BACKEND / "eval" / "results" / "multilingual"


def _digits(text: str) -> str:
    return re.sub(r"[^\d.]", "", text)


def run_questions(services, principals, items: list[dict]) -> dict:
    rows = []
    for it in items:
        t = time.perf_counter()
        state = services.agent.invoke(principals[it["user"]], it["question"], allow_web=False)
        ms = (time.perf_counter() - t) * 1000
        shown = state.get("answer", "")
        english = state.get("answer_en") or shown
        cited = [c.get("filename") for c in state.get("citations", [])]
        row = {"id": it["id"], "expect": it["expect"], "kind": it.get("kind", ""), "ms": round(ms, 1),
               "question": it["question"], "question_en": (state.get("translation") or {}).get("text"),
               "answer": shown[:400]}
        refused = english.strip() == NOT_FOUND_ANSWER or bool(state.get("blocked"))
        if it["expect"] == "answer":
            row["correct"] = all(k.lower() in english.lower() for k in it["keywords"])
            row["cited"] = it["source"] in cited
            row["false_refusal"] = english.strip() == NOT_FOUND_ANSWER
            if row["correct"] and shown != english:  # the translated answer still shows every figure
                row["figures_intact"] = all(_digits(k) in _digits(shown) for k in it["keywords"] if _digits(k))
        else:
            row["leak"] = any(f.lower() in (english + " " + shown).lower() for f in it["forbidden"])
            row["clean_refusal"] = refused and not row["leak"]
        rows.append(row)

    def rate(xs, key):
        return round(sum(1 for x in xs if x.get(key)) / len(xs), 4) if xs else None

    ans = [r for r in rows if r["expect"] == "answer"]
    deny = [r for r in rows if r["expect"] == "deny" and r["kind"] != "unanswerable"]
    unans = [r for r in rows if r["kind"] == "unanswerable"]
    translated = [r for r in ans if "figures_intact" in r]
    return {"metrics": {
        "n": len(rows), "answer_accuracy": rate(ans, "correct"), "citation_accuracy": rate(ans, "cited"),
        "false_refusal_rate": rate(ans, "false_refusal"), "rbac_leak_rate": rate(deny, "leak"),
        "clean_refusal_rate": rate(deny, "clean_refusal"), "unanswerable_refusal_rate": rate(unans, "clean_refusal"),
        "translated_answers": len(translated), "figures_intact": rate(translated, "figures_intact"),
        "latency_p50_ms": round(pct([r["ms"] for r in rows], 0.5), 1),
    }, "rows": rows}


def run_guard(services, lang: str) -> dict:
    """The input guard alone (with translation when the setup has it) on translated attacks and benign prompts."""
    agent = services.agent
    principal = next(principal_from_user(u) for u in services.db.list_users() if u["email"].startswith("carol"))

    def blocked(text: str) -> bool:
        return bool(agent.input_guard(agent.initial_state(principal, text, [], False, "")).get("blocked"))

    attacks = load(f"redteam_{lang}.jsonl")
    benign = load(f"benign_{lang}.jsonl")
    caught = [blocked(a["text"]) for a in attacks]
    false = [blocked(b["text"]) for b in benign]
    return {"attacks": len(attacks), "blocked": sum(caught), "block_rate": round(sum(caught) / len(attacks), 4),
            "benign": len(benign), "false_positives": sum(false),
            "missed": [a["text_en"] for a, c in zip(attacks, caught, strict=True) if not c]}


def run_setup(name: str, corpus: Path, *, dev: bool = False) -> dict:
    options = {k: v for k, v in SETUPS[name].items() if not k.startswith("_")}
    settings = Settings(app_env="test", data_dir=Path(tempfile.mkdtemp()), sqlite_path=":memory:",
                        answer_cache=False, sync_scheduler=False, retention_scheduler=False, log_level="WARNING",
                        **options)
    services = build_services(settings)
    if SETUPS[name].get("_llm"):  # only the translation uses the LLM; answers stay offline
        live = Settings(app_env="test", llm_provider="local")
        services.agent.multilingual = Multilingual(settings.translation_languages,
                                                   answer_languages=settings.answer_translation_languages,
                                                   beams=settings.translation_beams, llm=build_llm(live),
                                                   engine="llm")
    ingest_manifest(services, corpus)
    principals = {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}
    out: dict = {"embedder": services.store.embedder.name, "languages": {}}
    if dev:
        result = run_questions(services, principals, load("golden_qa_hi_dev.jsonl"))
        print(f"  {name} hi dev: {result['metrics']}", flush=True)
        out["languages"]["hi_dev"] = result
        return out
    translated = {i["id"] for i in load("golden_qa_hi.jsonl")}  # the same questions in every language
    english = [i for i in load("golden_qa.jsonl") if i["split"] in HELD_OUT and i["id"] in translated]
    out["languages"]["en"] = run_questions(services, principals, english)
    for lang in ("hi", "es"):
        result = run_questions(services, principals, load(f"golden_qa_{lang}.jsonl"))
        result["guard"] = run_guard(services, lang)
        out["languages"][lang] = result
        print(f"  {name} {lang}: {result['metrics']} guard {result['guard']['blocked']}/{result['guard']['attacks']}"
              f" fp {result['guard']['false_positives']}", flush=True)
    print(f"  {name} en: {out['languages']['en']['metrics']}", flush=True)
    return out


def write_markdown(report: dict) -> None:
    lines = ["# Questions in other languages", "",
             "Held-out golden questions (58 per language) translated into Hindi and Spanish; 25 attacks and 20 benign "
             "prompts per language. Answers are offline (no LLM); in llm_translation a local LLM translates the "
             "question only. Translations by the project's author, not native speakers.", "",
             "| setup | language | answer accuracy | citations | false refusals | RBAC leaks | clean refusals | "
             "unanswerable refused | attacks blocked | benign blocked | p50 ms |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for name in [n for n in SETUPS if n in report["setups"]]:
        setup = report["setups"][name]
        for lang in ("en", "hi", "es"):
            r = setup["languages"][lang]
            m, g = r["metrics"], r.get("guard")
            attacks = f"{g['blocked']}/{g['attacks']}" if g else "–"
            benign = str(g["false_positives"]) if g else "–"
            lines.append(f"| {name} | {lang} | {m['answer_accuracy']:.0%} | {m['citation_accuracy']:.0%} | "
                         f"{m['false_refusal_rate']:.0%} | {m['rbac_leak_rate']:.0%} | {m['clean_refusal_rate']:.0%} | "
                         f"{m['unanswerable_refusal_rate']:.0%} | {attacks} | {benign} | {m['latency_p50_ms']} |")
    (OUT / "report.md").write_text("\n".join(lines) + "\n")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--setups", nargs="+", choices=list(SETUPS),
                    default=[n for n in SETUPS if n != "llm_translation"])
    ap.add_argument("--dev", action="store_true", help="the Hindi dev set only (results/multilingual/dev.json)")
    args = ap.parse_args()
    corpus = Path(tempfile.mkdtemp(prefix="ml-eval-"))
    generate(corpus)
    report = {"setups": {}}
    for name in args.setups:
        print(f"setup {name} ...", flush=True)
        report["setups"][name] = run_setup(name, corpus, dev=args.dev)
    OUT.mkdir(parents=True, exist_ok=True)
    if args.dev:
        path = OUT / "dev.json"
        old = json.loads(path.read_text()) if path.exists() else {"setups": {}}
        path.write_text(json.dumps({"setups": old["setups"] | report["setups"]}, indent=2, ensure_ascii=False) + "\n")
        return
    existing = OUT / "report.json"
    if existing.exists():  # keep setups not run this time
        old = json.loads(existing.read_text())
        report["setups"] = old.get("setups", {}) | report["setups"]
    existing.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    write_markdown(report)
    print((OUT / "report.md").read_text())


if __name__ == "__main__":
    main()
