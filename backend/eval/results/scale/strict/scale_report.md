# Scale test

Corpus: 20,099 chunks (collection reused from an earlier run). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: none, Qdrant server, collection status green.

## Retrieval with RBAC filters

994 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 37.1 ms, p95 52.7 ms, p99 61.2 ms.
Every one of the 5,964 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 90% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 1.00 | 1.0 | 1291.5 |
| test | 0.90 (-0.10) | 0.95 | 0.95 | 0.00 | 0.88 | 0.8333 | 1091.6 |
| hard_dev | 0.21 (-0.36) | 0.21 | 0.57 | 0.00 | 0.00 | - | 1060.7 |
| hard_test | 0.29 (-0.43) | 0.29 | 0.64 | 0.00 | 0.00 | - | 1294.6 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → 'Here is what I found in the sources available to you:\n- Other decision points: If there is no match, but you still want to add to retirement savings, then you c'
* `q23` (bob): What is the employer HSA contribution? → 'Here is what I found in the sources available to you:\n- "Even if your employer decides not to include the HSA contributions in Box 12, the IRS will still be inf'
* `q41` (carol): What was total revenue in Q3 2026? → 'Here is what I found in the sources available to you:\n- Total revenue increased 19% to $502.4 million in 2019 from $420.5 million in 2018. •Net income increased'
* `u08` (bob): Does the company pay for tuition if I study for a master's degree? → "Here is what I found in the sources available to you:\n- Tl;dr by anecdata I paid for my master's degree from investments/savings with a HELOC backstop It appear"
* `s02` (alice): By when must the Austin data center expansion be completed? → 'Here is what I found in the sources available to you:\n- RESOLVED, that the Board approves a capital expenditure budget of $4.2 million for the Austin data cente'
* `h01` (carol): Do I get money for working from home? → 'Here is what I found in the sources available to you:\n- If my husband worked and I diligently tried to save money in other areas we were not currently saving mo'
* `h03` (erin): I got a suspicious email, who should I tell? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h11` (dave): How big a price cut can my manager sign off on? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h12` (admin): Who is allowed to sign a $2M deal? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `h13` (bob): How often do performance reviews happen? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t01` (carol): Do vacation days roll over into January? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t03` (dave): How long do I have to file a receipt for reimbursement? → 'Here is what I found in the sources available to you:\n- In order for the reimbursement to be non-taxable, there has to be a reimbursement plan and policy set up'
* `t05` (alice): How much are we planning to spend on engineering staff next year? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t06` (alice): Who needs to sign off on a $40,000 purchase? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t07` (bob): How much does the cheaper health plan cost me per month? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"
* `t12` (dave): A client wants money back after 30 days, who decides? → "I couldn't find information about that in the documents you have access to. Try rephrasing, or ask your manager if you need access to another department's docum"

> Run with `STRICT_ANSWERS=auto` (on: every user reads more than 1,000 chunks here). Latencies in this run are not comparable with the baseline report: a local LLM evaluation shared the CPU. Measured interleaved instead, strict answers add about 16 ms (see sweep_dev.json).
