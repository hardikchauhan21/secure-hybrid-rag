# Scale test

Corpus: 20,101 chunks (collection reused from an earlier run). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: none, Qdrant server, collection status green.

## Retrieval with RBAC filters

1,050 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 16.4 ms, p95 18.8 ms, p99 22.0 ms.
Every one of the 6,300 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 1.00 | 1.0 | 524.7 |
| hard_dev | 0.21 (-0.36) | 0.21 | 0.57 | 0.00 | 0.00 | - | 480.2 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → 'Here is what I found in the sources available to you:\n- Other decision points: If there is no match, but you still want to add to retirement savings, then you c'
* `h01` (carol): Do I get money for working from home? → 'Here is what I found in the sources available to you:\n- If my husband worked and I diligently tried to save money in other areas we were not currently saving mo'
* `h03` (erin): I got a suspicious email, who should I tell? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h11` (dave): How big a price cut can my manager sign off on? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h12` (admin): Who is allowed to sign a $2M deal? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h13` (bob): How often do performance reviews happen? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
