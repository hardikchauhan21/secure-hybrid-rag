# Scale test

Corpus: 10,385 documents, 20,101 chunks (demo corpus + 10,369 public distractors). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: none, Qdrant server, collection status green.

## Ingestion (parse, chunk, injection scan, embed, index)

| source | docs | chunks | seconds | docs/s | chunks/s | p95 per doc (ms) | quarantined chunks |
|---|---:|---:|---:|---:|---:|---:|---:|
| demo | 16 | 55 | 3.0 | 5.32 | 18.3 | None | 1 |
| edgar | 369 | 6,420 | 305.9 | 1.21 | 21.0 | 1231.6 | 0 |
| fiqa | 10,000 | 13,626 | 561.2 | 17.82 | 24.3 | 146.5 | 2 |

## Retrieval with RBAC filters

1,050 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 16.7 ms, p95 20.0 ms, p99 22.8 ms.
Every one of the 6,300 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 1.00 | 1.0 | 510.6 |
| hard_dev | 0.21 (-0.36) | 0.21 | 0.57 | 0.00 | 0.00 | - | 476.5 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → 'Here is what I found in the sources available to you:\n- Other decision points: If there is no match, but you still want to add to retirement savings, then you c'
* `h01` (carol): Do I get money for working from home? → 'Here is what I found in the sources available to you:\n- If my husband worked and I diligently tried to save money in other areas we were not currently saving mo'
* `h03` (erin): I got a suspicious email, who should I tell? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h11` (dave): How big a price cut can my manager sign off on? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h12` (admin): Who is allowed to sign a $2M deal? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h13` (bob): How often do performance reviews happen? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
