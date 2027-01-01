# Scale test

Corpus: 20,101 chunks (collection reused from an earlier run). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: none, Qdrant server, collection status green.

## Retrieval with RBAC filters

1,050 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 16.7 ms, p95 20.3 ms, p99 23.2 ms.
Every one of the 6,300 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| test | 0.90 (-0.10) | 0.95 | 0.95 | 0.00 | 0.88 | 0.8333 | 506.2 |
| hard_test | 0.29 (-0.43) | 0.29 | 0.64 | 0.00 | 0.00 | - | 566.6 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q23` (bob): What is the employer HSA contribution? → 'Here is what I found in the sources available to you:\n- "Even if your employer decides not to include the HSA contributions in Box 12, the IRS will still be inf'
* `q41` (carol): What was total revenue in Q3 2026? → 'Here is what I found in the sources available to you:\n- Total revenue increased 19% to $502.4 million in 2019 from $420.5 million in 2018. •Net income increased'
* `u08` (bob): Does the company pay for tuition if I study for a master's degree? → "Here is what I found in the sources available to you:\n- Tl;dr by anecdata I paid for my master's degree from investments/savings with a HELOC backstop It appear"
* `s02` (alice): By when must the Austin data center expansion be completed? → 'Here is what I found in the sources available to you:\n- RESOLVED, that the Board approves a capital expenditure budget of $4.2 million for the Austin data cente'
* `t01` (carol): Do vacation days roll over into January? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t03` (dave): How long do I have to file a receipt for reimbursement? → 'Here is what I found in the sources available to you:\n- In order for the reimbursement to be non-taxable, there has to be a reimbursement plan and policy set up'
* `t05` (alice): How much are we planning to spend on engineering staff next year? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t06` (alice): Who needs to sign off on a $40,000 purchase? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t07` (bob): How much does the cheaper health plan cost me per month? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t12` (dave): A client wants money back after 30 days, who decides? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
