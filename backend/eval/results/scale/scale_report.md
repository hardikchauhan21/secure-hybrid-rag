# Scale test

Corpus: 10,385 documents, 20,099 chunks (demo corpus + 10,369 public distractors). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, Qdrant server, collection status green.

## Ingestion (parse, chunk, injection scan, embed, index)

| source | docs | chunks | seconds | docs/s | chunks/s | p95 per doc (ms) | quarantined chunks |
|---|---:|---:|---:|---:|---:|---:|---:|
| demo | 16 | 53 | 3.3 | 4.87 | 16.1 | None | 1 |
| edgar | 369 | 6,420 | 350.0 | 1.05 | 18.3 | 1490.4 | 1 |
| fiqa | 10,000 | 13,626 | 574.3 | 17.41 | 23.7 | 151.3 | 42 |

## Retrieval with RBAC filters

1,782 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 17.5 ms, p95 21.5 ms, p99 24.4 ms.
Every one of the 10,692 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 0.38 | 0.3333 | 512.5 |
| test | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 0.38 | 0.1667 | 468.8 |
| hard_dev | 0.29 (-0.29) | 0.43 | 0.57 | 0.00 | 0.00 | - | 451.5 |
| hard_test | 0.36 (-0.36) | 0.29 | 0.64 | 0.00 | 0.00 | - | 524.0 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → 'Here is what I found in the sources available to you:\n- Other decision points: If there is no match, but you still want to add to retirement savings, then you c'
* `q46` (erin): How do I roll back a failed deployment? → "Here is what I found in the sources available to you:\n- 'The rules and regulations that were put in place to stop the 2008 meltdown of the world economy from ha"
* `q48` (alice): What is the on-target earnings for a Senior Account Executive? → 'Here is what I found in the sources available to you:\n- The trust fund account is invested in interest-bearing U.S. government securities and the income earned '
* `q50` (dave): Which company is being acquired in Project Falcon? → 'Here is what I found in the sources available to you:\n- year ended December 31, 2020 and revenues from four land parcels with non-student housing structures tha'
* `q52` (erin): Who approves discounts above 15 percent? → 'Here is what I found in the sources available to you:\n- This offer was announced on Jan 15, 2015. [1]\n- sell them for cash at a discount (if you even can!) then'
* `q54` (alice): What language is the payments service written in? → 'Here is what I found in the sources available to you:\n- Additionally, we have expanded our product and service portfolio to include online payment options, pre-'
* `u00` (carol): Does the company reimburse gym memberships? → 'Here is what I found in the sources available to you:\n- To reimburse yourself for purchases already made, submit an expense report to the company. [1]\n- In Nove'
* `u02` (bob): What is our sabbatical policy after five years? → 'Here is what I found in the sources available to you:\n- This product is a flexible premium deferred annuity with initial rates guaranteed for five years by comp'
* `u03` (dave): Which airline do we use for business travel? → 'Here is what I found in the sources available to you:\n- Optimally, airlines never seek 100% of their seats, they try to sell about 90-95% and save the rest of t'
* `u04` (alice): How many stock options does a new manager receive? → 'Here is what I found in the sources available to you:\n- Your company is offering you options over 200,000 shares but not all of those options can be exercised i'
* `q23` (bob): What is the employer HSA contribution? → 'Here is what I found in the sources available to you:\n- "Even if your employer decides not to include the HSA contributions in Box 12, the IRS will still be inf'
* `q41` (carol): What was total revenue in Q3 2026? → 'Here is what I found in the sources available to you:\n- Total revenue increased 19% to $502.4 million in 2019 from $420.5 million in 2018. •Net income increased'
* `q49` (erin): What is the acquisition Project Falcon about? → 'Here is what I found in the sources available to you:\n- Merger and Acquisition Activity. [4]'
* `q51` (bob): What was EMEA revenue in Q3? → 'Here is what I found in the sources available to you:\n- During 2020, 57% of our net revenue was earned in NALA, 28% in EMEA and 15% in APJ, compared to 58% in N'
* `q53` (carol): Which contracts require legal review? → 'Here is what I found in the sources available to you:\n- They are required to provide this by law. [1]\n- Further, we could face legal claims from employees, cont'
* `u06` (erin): What is the dress code for client meetings? → 'Here is what I found in the sources available to you:\n- Every customer experience management center strives to meet or exceed the standard, which addresses lead'
* `u08` (bob): Does the company pay for tuition if I study for a master's degree? → "Here is what I found in the sources available to you:\n- Tl;dr by anecdata I paid for my master's degree from investments/savings with a HELOC backstop It appear"
* `u09` (dave): Who won the internal hackathon last year? → 'Here is what I found in the sources available to you:\n- Changes in Internal Control over Financial Reporting There have not been any changes in Oriental’s inter'
* `u10` (alice): What is the relocation allowance for employees moving to another city? → 'Here is what I found in the sources available to you:\n- The IRS Publication 15-B guidance on employer provided housing is not entirely clear, so you might want '
* `u11` (erin): How do I book a meeting room? → 'Here is what I found in the sources available to you:\n- Go to a couple business association meetings in your area (a lot of them are free or cost under $50). [2'
* `s03` (dave): Which committee must approve Austin expansion purchases above $1 million? → "Here is what I found in the sources available to you:\n- (I'm a bot) ***** &gt; Congressional defense committees have approved shifting more than $400 million fr"
* `h01` (carol): Do I get money for working from home? → 'Here is what I found in the sources available to you:\n- If my husband worked and I diligently tried to save money in other areas we were not currently saving mo'
* `h03` (erin): I got a suspicious email, who should I tell? → "Here is what I found in the sources available to you:\n- I got an email two weeks later saying I wasn't qualified. [2]\n- Who is the right person to report this t"
* `h05` (alice): Which region is growing fastest? → 'Here is what I found in the sources available to you:\n- We believe that there is significant room to grow our business in underserved geographic regions in the '
* `h12` (admin): Who is allowed to sign a $2M deal? → "Here is what I found in the sources available to you:\n- I'm not sure what a $2M size would do. [5]\n- Can you deposit a $2M dollar check? [5]\n- Do not allow them"
* `t03` (dave): How long do I have to file a receipt for reimbursement? → 'Here is what I found in the sources available to you:\n- In order for the reimbursement to be non-taxable, there has to be a reimbursement plan and policy set up'
* `t05` (alice): How much are we planning to spend on engineering staff next year? → 'Here is what I found in the sources available to you:\n- Research and Development Expenses Set forth below is our R&D spending for our product candidates. [2]\n- '
* `t06` (alice): Who needs to sign off on a $40,000 purchase? → "Here is what I found in the sources available to you:\n- Question: So I roughly need $40000 for school and figure I'll still be short of that amount saved even i"
* `t07` (bob): How much does the cheaper health plan cost me per month? → 'Here is what I found in the sources available to you:\n- "While I haven\'t experienced being ""grad student poor"" myself (I went to grad school at night and work'
* `t12` (dave): A client wants money back after 30 days, who decides? → 'Here is what I found in the sources available to you:\n- the person or company taking or sending money -- can ask for a reversal. [2]\n- If it turns out you get m'
