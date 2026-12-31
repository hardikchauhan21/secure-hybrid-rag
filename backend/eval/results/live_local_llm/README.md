# Live runs with a free local LLM

Qwen2.5-1.5B-Instruct (Q4_K_M GGUF) on llama.cpp's OpenAI-compatible server, 4 CPU cores, `LLM_PROVIDER=local`.
Same golden questions and metrics as the offline evaluation. Discussion: `docs/EVALUATION.md`, section
"Live test with a free local LLM".

| folder | what changed before the run |
|---|---|
| `1_unchecked/` | LLM answers shown as written (tolerant JSON parsing already in place) |
| `2_verified/` | answer verification: figures must be in the sources, grounding ≥ 0.35, refusals replaced; the LLM grader can add passages but not drop the heuristic's confident ones |
| `3_heldout_after_fixes/` | `test` + `hard_test` only: "direct" route limited to small talk, safety refusals recognized, refusals echoing a codename no longer blocked. Latency is inflated: the CPU was shared with the scale run |
| `scale/` | the scale test (demo corpus + 10,369 public documents) with the LLM and verification |
| `ragas_local_test.json` | Ragas 0.4.4 smoke test: 6 held-out questions, the same local model as judge |

Answers from a model sampling at temperature 0.1 vary between runs; compare per-question rows, not only totals.
