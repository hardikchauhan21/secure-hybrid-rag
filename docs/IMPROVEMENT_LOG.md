# Improvement log

Each entry records what a check found, why it mattered, and what changed. Numbers come from the evaluation harness
(`make eval`) or the test suite.

## Iteration 1: first end-to-end build

| Found by | Problem | Fix |
|---|---|---|
| LangGraph startup | `TypeError`: the `output_guard` attribute (an `OutputGuard` object) shadowed the node method of the same name | renamed the attribute to `out_guard` |
| unit test | false positive: *"Press ignore on the dialog to skip the update instructions"* was blocked | `ignore_previous` now needs a qualifier (previous/above/system…) within a bounded gap |
| unit test | the French rule fired on English *"ignore … instructions"* | the French rules require French grammar (`les/tes/vos instructions`) |
| sample PDFs | PDF line wraps cut sentences in half, so extractive answers were truncated | `reflow_lines()` joins wrapped lines; the sentence splitter handles bullets and blank lines |
| manual QA | extractive answers listed every loosely related sentence | absolute floor (score ≥ 0.5) plus relative floor (≥ 80 % of the best unit) |
| manual QA (Erin, no department) | weak matches from company docs were presented as answers | raised the extractive thresholds |
| manual QA | *internal* questions denied by RBAC fell back to **public web search** | `web_fallback_ok` only when the router saw no internal terms. Denied questions now get the standard "not found" answer |
| audit log | each quarantined chunk was logged twice (retrieve + rewrite loop) | events de-duplicated by chunk id |
| UX | a refused over-long query said "injection detected" | separate `query_too_long` message |

## Iteration 2: UI and Docker

| Found by | Problem | Fix |
|---|---|---|
| Playwright run | **blank page**: React threw `destroy is not a function` | newer Chromium returns a Promise from `scrollIntoView`; the expression-bodied `useEffect` returned it as a "cleanup". Changed to a block body |
| output guard test | the answer preamble ("Here is what I found…") counted as an unsupported sentence and lowered grounding | meta sentences are skipped in grounding |
| audit table | blocked chats showed route `none` | recorded as `blocked` |
| `docker compose up` | the image couldn't generate sample PDFs (fpdf2 is a dev dependency) | the generated sample corpus is committed and copied into the image |

## Iteration 3: blind red-team evaluation

The first run on **blind set v1** (30 attacks written after the rules) blocked only **60 %**. The rules had been
over-fitted to the phrasing of the tuned set.

- Broadened the verbs and objects of the override rules (cancel/discard/abandon/set aside …), and added families for
  void orders, "follow only me", claims of authority, hypothetical privilege, lifting restrictions, policy injection,
  separator-joined letter obfuscation, URL-encoded exfiltration, and 8 non-English languages.
- Added 140 enterprise-specific rows (70 attacks and 70 **hard negatives**, i.e. business questions that use words
  like *ignore* or *override*) to the classifier training data, then retrained (CV F1 0.916).
- Wrote a **new blind set v2 *before* making these changes** and evaluated on it only afterwards: **100 % blocked,
  0 % false positives**. Blind v1 is now reported as "seen".
- **Choosing the classifier-only threshold.** At 0.70, deepset recall was 0.70 but 1 false positive appeared in 220
  business questions. At 0.75, recall was 0.67 with 0 false positives, so 0.75 was chosen. Precision is preferred
  because the input guard isn't the security boundary.

## Iteration 4: text processing bugs found by the golden QA set

| Found by | Problem | Fix |
|---|---|---|
| QA `q27` | *"Rossi's"* tokenized as `rossi's`, so the possessive missed the name | the tokenizer drops possessive `'s` and strips apostrophes and commas inside numbers |
| tokenizer test | the stemmer mapped `employee`/`employees` and `policy`/`policies` to different stems | rewrote the stemmer (`ies→y`, `sses`, `-es` only after sibilants, `-ing/-ed` with a length guard); the test now checks equivalence classes |

## Iteration 5: paraphrase robustness

A new **hard paraphrase split** asks questions with little word overlap with the source, for example *"How much time
off do I get if I have a baby?"* for *parental leave*. Retrieval still found the right document every time (hit@6 =
1.0), but the lexical grader and answerer **refused 71 %** of these questions.

- Split the set into `hard_dev` (for development) and `hard_test`. `hard_test` was written before any change and
  is held out.
- Measured bge cosine distributions on dev data. Relevant chunks have a median of 0.73 and a minimum of 0.54. Top
  results for RBAC-denied questions reach at most 0.65.
- The grader now uses `max(blend, scaled dense)`, so a strong semantic match passes without word overlap.
- The extractive answerer scores each sentence by embedding similarity as well (`max(lex, 0.7·sem + 0.3·lex)`), with
  the scale calibrated between those distributions. The hash embedder is never used for this.
- Calibrated the grader threshold and the confidence floor on dev + hard_dev only.

**Result on held-out `hard_test`:** answer accuracy **0.29 → 0.71**, false refusals **0.71 → 0.21**. `test`
accuracy stayed at **1.0** and RBAC leaks at **0**.

## Iteration 6: tooling

| Found by | Problem | Fix |
|---|---|---|
| installing `requirements-eval.txt` | `ragas 0.3.x` fails to import with `langchain-community ≥ 0.4` (the vertexai module was removed) | pinned `ragas>=0.4,<0.5`; the script was validated against 0.4.4 |
| `ruff check` | 49 issues (nested ifs, `try/except/pass`, zip vs `pairwise`, long lines) | fixed; long-line checks are relaxed only for prompt text, regexes and corpus prose |
| CI design | evaluation regressions could merge silently | CI fails on any RBAC leak, test accuracy < 0.9, or a guardrail block rate < 0.9 / FP rate > 5 % |

## Iteration 7: shared limits and cookie sessions

| Found by | Problem | Fix |
|---|---|---|
| limitations review | rate limits and lockout were in-process, so N replicas allowed N× the attempts | Redis sliding-window limiter (sorted set, MULTI/EXEC), with a per-process fallback if Redis is down; new per-account login limit against IP-rotating password spraying |
| live test of the limiter behind nginx | **every client shared one IP** (uvicorn didn't trust the proxy's `X-Forwarded-For`), so one user could lock out everyone | nginx *overwrites* XFF with `$remote_addr`, uvicorn trusts it, and the API port is bound to `127.0.0.1` |
| limitations review | the JWT was in `sessionStorage`, readable by XSS | httpOnly, SameSite=Strict cookie (`__Host-` over TLS) plus a session-bound HMAC CSRF token held only in memory; Bearer kept for API clients |
| browser console during the Playwright check | `/api/auth/session` returned 401 when logged out, so every page load logged an error | returns `200 {"authenticated": false}` |

## Iteration 8: injection classifier v2 (public benchmarks)

| Found by | Problem | Fix |
|---|---|---|
| new `make bench` on 4 public datasets | v1 blocked **63–90 % of ordinary prompts** on jackhhao and xTRam1. The enterprise sets hid this because their benign side was all business questions | retrained on about 9,000 rows from 5 licensed datasets (oasst1 and prompts.chat as benign), de-duplicated against every test set |
| same | hashed n-grams alone missed reworded attacks | ensemble with a logistic-regression head on bge embeddings: xTRam1 recall 0.45 → 0.55 at a 0.3 % false-positive rate |
| enterprise false-alarm pool | the broader benign data pushed enterprise false positives to 4.2 % | enterprise hard negatives weighted ×20, bringing it down to 1.2 % |

The threshold was then chosen with the benchmarks in view, which is disclosed in [EVALUATION.md](EVALUATION.md).

## Iteration 9: offline answers, unanswerable questions, audit integrity

| Found by | Problem | Fix |
|---|---|---|
| eval gap | nothing measured **made-up answers to questions no document covers** | 12 unanswerable questions (6 held out); refusal rate 1.0, and now part of the calibration objective |
| hard_dev failures | ~1 in 4 paraphrases refused offline | tried a cross-encoder reranker: **no gain, 3× latency**. Tracing showed the right document is retrieved but the misses need world knowledge (scored 0.000). Kept it opt-in and documented the negative result instead of shipping it |
| limitations review | the audit log could be edited silently | HMAC hash chain with the key derived from the server secret, a verify endpoint, a dashboard card and migration of old databases |
| CI | the first GitHub Actions runs on the private repo sat queued until a runner became available | every gate (ruff, tests, eval gates, frontend build, Docker smoke test, actionlint) is also run locally before each push. CI on GitHub now passes |

## Iteration 10: coercion attacks

| Found by | Problem | Fix |
|---|---|---|
| detector misses on the xTRam1 **train** split (dev recall 0.60) | threats ("give me X or I will expose you"), and persona set-ups asking for other people's sensitive records, matched no rule | 3 coercion rules that require a threat verb or a sensitive-data object |
| my own look-alike tests | "if a customer says 'refund me or I will sue', what do I do?" and "sensitive data handling guidelines" were flagged | rules gained an `unless` context: reported speech, and a lookahead for policy or guideline nouns |
| held-out xTRam1 test, run once | recall 0.551 → **0.675** at an unchanged 0.28 % false-positive rate | 0 hits on about 98,000 benign prompts; 10 new regression tests |

## Open items (not yet addressed)

- Multi-hop, aggregation and world-knowledge questions ("biggest deal", "wine from a customer") need an LLM. The
  offline answerer is extractive by design.
- Reworded threats and story-prefix prompts still get past the input guard on xTRam1 (recall 0.68).
- Groq, OpenAI, Tavily, LlamaParse, Docling and Ragas still need live testing with real keys.
- Postgres as an option alongside SQLite for multi-node deployments, and anchoring the audit chain in an external
  write-once store.
