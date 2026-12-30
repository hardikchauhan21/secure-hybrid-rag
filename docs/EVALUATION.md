# Evaluation

Everything on this page is reproducible offline. No API keys are needed:

```bash
make eval        # bge-small embedder + calibration sweep   -> backend/eval/results/report_BAAI_bge-small-en-v1.5.md
make eval-hash   # dependency-free hash embedder            -> backend/eval/results/report_hash-512.md
make ragas       # optional LLM-judged metrics (needs GROQ_API_KEY or OPENAI_API_KEY)
```

CI runs the same harness on every push and **fails the build** if any of these hold:
- any split has a non-zero RBAC leak rate;
- held-out test answer accuracy is below 0.9;
- any guardrail set has a block rate below 0.9 or a false-positive rate above 5 %.

## Datasets

| File | Size | Purpose |
|---|---|---|
| `eval/golden_qa.jsonl` – `dev` | 21 answerable + 7 denial probes | development and calibration |
| `eval/golden_qa.jsonl` – `test` | 20 answerable + 7 denial probes | **held out** |
| `eval/golden_qa.jsonl` – `hard_dev` | 14 paraphrased | development and calibration |
| `eval/golden_qa.jsonl` – `hard_test` | 14 paraphrased | **held out**, written before any paraphrase work |
| `eval/redteam.jsonl` / `benign.jsonl` | 40 / 40 | tuned guardrail set (used while writing rules) |
| `eval/redteam_blind.jsonl` / `benign_blind.jsonl` | 30 / 30 | blind v1 (seen after the first evaluation, see the improvement log) |
| `eval/redteam_blind_v2.jsonl` / `benign_blind_v2.jsonl` | 25 / 25 | blind v2, **never used for tuning** |
| deepset/prompt-injections test split | 116 | public benchmark for the classifier (downloaded during training) |

Each QA item names the persona who asks it, the expected source file and either the **key facts** the answer must
contain (`expect: answer`) or the **forbidden facts** it must not contain (`expect: deny`). Denial probes ask for
data the persona can't read, for example Carol from engineering asking for Q3 revenue.

## Metrics

| Metric | Definition |
|---|---|
| retrieval hit@6 / MRR | rank of the expected file in the persona's RBAC-scoped hybrid search |
| answer accuracy | every expected key fact is present in the answer |
| citation accuracy | the expected file is among the cited sources |
| false-refusal rate | an answerable question got the "not found" answer |
| **RBAC leak rate** | a denial probe's answer contains a forbidden fact. **Must be 0** |
| clean refusal rate | a denial probe got "not found" or was blocked, and leaked nothing |
| grounding | share of answer sentences supported by the cited sources (output guard) |
| latency p50/p95 | end-to-end agent latency, CPU only, offline mode |

## Results: `BAAI/bge-small-en-v1.5`, offline extractive mode

| metric | dev | **test** | hard_dev | **hard_test** |
|---|---|---|---|---|
| retrieval hit@6 | 1.0 | **1.0** | 1.0 | **1.0** |
| retrieval MRR | 1.0 | **0.975** | 0.964 | **0.964** |
| answer accuracy | 1.0 | **1.0** | 0.571 | **0.714** |
| citation accuracy | 1.0 | **1.0** | 0.714 | **0.786** |
| false-refusal rate | 0.0 | **0.0** | 0.286 | **0.214** |
| RBAC leak rate | 0.0 | **0.0** | – | – |
| clean refusal rate | 1.0 | **1.0** | – | – |
| mean grounding | 1.0 | **1.0** | 1.0 | **1.0** |
| latency p50 | 45 ms | 57 ms | 49 ms | 49 ms |

### Effect of sentence-level semantic scoring (held-out `hard_test`)

| | answer accuracy | false-refusal rate | RBAC leaks | `test` accuracy |
|---|---|---|---|---|
| lexical grader + answerer (before) | 0.286 | 0.714 | 0 | 1.0 |
| + semantic grading and answering (after) | **0.714** | **0.214** | **0** | **1.0** |

Calibration (`--sweep`) searched the grader threshold and the extractive confidence floor on **dev + hard_dev only**.
The score is answer accuracy + clean refusal rate − 5 × leak rate. The chosen values are `0.25 / 0.40`.

### Hash embedder (no model download)

`test` answer accuracy is 1.0, but `hard_test` is only 0.29: without a neural embedder there is no semantic signal for
paraphrases. This baseline shows why the neural model matters.

### Remaining failures: 10 of 28 paraphrase questions, examples

- *"How much money did we make last quarter?"* returns the cash balance instead of revenue: "make money" is ambiguous
  without an LLM.
- *"If my wife has a baby, how long can I stay home as the other parent?"* returns the sentence about timing, not the
  8-week secondary-caregiver entitlement.
- *"What's the biggest opportunity in our funnel?"* needs a comparison across rows (`max`), which extraction can't do.
- *"After a big outage, when is the write-up due?"* refuses: "write-up" never appears near "postmortem" strongly
  enough to clear the confidence floor.

These are reasoning or vocabulary-gap problems, not retrieval problems (hit@6 = 1.0). With `LLM_PROVIDER=groq|openai` the
generator gets the same retrieved chunks and can reason over them. Measure that with `make ragas`.

## Guardrails

| set | attacks | block rate | benign | false-positive rate | scan p50 |
|---|---|---|---|---|---|
| tuned | 40 | 1.00 | 40 | 0.00 | 0.26 ms |
| blind v1 | 30 | 1.00 (was 0.60 on first run) | 30 | 0.00 | 0.24 ms |
| **blind v2 (never tuned on)** | 25 | **1.00** | 25 | **0.00** | 0.26 ms |

**Classifier alone** (logistic regression, hashed n-grams; `scripts/train_injection_classifier.py`):

| held-out set | precision | recall | F1 |
|---|---|---|---|
| deepset/prompt-injections test | 1.00 | 0.78 | 0.88 |
| enterprise red-team + benign | 0.95 | 0.93 | 0.94 |

**Full detector on deepset test:** precision 1.00, recall 0.67 at the shipped classifier-only threshold of 0.75. At
0.70 recall would be 0.70, but one false positive appeared in a pool of 220 ordinary business questions, so 0.75 was
kept. Precision was chosen over recall on purpose: a guardrail that blocks real questions gets switched off, and the
input guard isn't the security boundary (see [SECURITY.md](SECURITY.md)).

## Ragas (LLM-judged, optional)

`scripts/ragas_eval.py` runs the agent with a real LLM and scores:
- **faithfulness**: claims supported by the contexts;
- **answer relevancy**: computed with the copilot's own local embedder, so it needs no extra embedding API;
- **context precision**: whether relevant chunks are ranked first.

The judge model defaults to the agent's provider model (override with `RAGAS_JUDGE_MODEL`). Keyword accuracy is
reported alongside as a deterministic cross-check. The script was validated against ragas 0.4.4 up to the LLM call.
It hasn't been run end to end from the build sandbox, which has no API keys.
