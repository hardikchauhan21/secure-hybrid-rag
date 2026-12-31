# Scale test

Corpus: 20,099 chunks (collection reused from an earlier run). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: Xenova/ms-marco-MiniLM-L-6-v2, Qdrant server, collection status green.

## Retrieval with RBAC filters

594 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 17.3 ms, p95 21.0 ms, p99 24.6 ms.
Every one of the 3,564 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 1.00 | 1.0 | 1245.5 |
| test | 0.95 (+0.00) | 0.95 | 0.95 | 0.00 | 1.00 | 0.8333 | 1235.3 |
| hard_dev | 0.21 (+0.00) | 0.29 | 0.57 | 0.00 | 0.00 | - | 1052.4 |
| hard_test | 0.14 (+0.00) | 0.14 | 0.64 | 0.00 | 0.00 | - | 1152.6 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → 'Here is what I found in the sources available to you:\n- In my opinion, much of the magic of the retirement account is with 401(k) matched deposits. [1]\n- Roth 4'
* `u08` (bob): Does the company pay for tuition if I study for a master's degree? → "Here is what I found in the sources available to you:\n- Tl;dr by anecdata I paid for my master's degree from investments/savings with a HELOC backstop It appear"
