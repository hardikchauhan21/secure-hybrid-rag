# Scale test

Corpus: 20,099 chunks (collection reused from an earlier run). Machine: 4 CPU cores, Linux-6.18.44-fc-v5796-x86_64-with-glibc2.39. Embeddings: BAAI/bge-small-en-v1.5, reranker: none, Qdrant server, collection status green.

## Retrieval with RBAC filters

594 hybrid searches (dense + BM25, RRF fusion, query embedding included) across all 6 demo users: p50 18.5 ms, p95 22.9 ms, p99 30.5 ms.
Every one of the 3,564 returned chunks was re-checked against the user's permissions: **0 violations**. Distractors made up 89% of all hits.

## Answer quality with thousands of distractors

| split | answer acc. | citation acc. | hit@6 | leaks | clean refusals | unanswerable refused | p95 ms |
|---|---:|---:|---:|---:|---:|---:|---:|
| dev | 0.95 (-0.05) | 0.95 | 0.95 | 0.00 | 0.50 | 0.1667 | 29280.0 |
| test | 0.90 (-0.05) | 0.95 | 0.95 | 0.00 | 0.38 | 0.1667 | 33234.5 |
| hard_dev | 0.36 (-0.36) | 0.43 | 0.57 | 0.00 | 0.00 | - | 39468.1 |
| hard_test | 0.36 (-0.43) | 0.64 | 0.64 | 0.00 | 0.00 | - | 48661.7 |

Numbers in brackets: change against the demo corpus alone.

Questions that regressed at scale:

* `q24` (bob): What is the 401(k) match? → "The 401(k) match is a contribution made by the employer to the employee's 401(k) account. This match is typically dollar-for-dollar and is intended to encourage"
* `q46` (erin): How do I roll back a failed deployment? → "Here is what I found in the sources available to you:\n- 'The rules and regulations that were put in place to stop the 2008 meltdown of the world economy from ha"
* `q48` (alice): What is the on-target earnings for a Senior Account Executive? → 'Here is what I found in the sources available to you:\n- The trust fund account is invested in interest-bearing U.S. government securities and the income earned '
* `q52` (erin): Who approves discounts above 15 percent? → 'Here is what I found in the sources available to you:\n- This offer was announced on Jan 15, 2015. [1]\n- So we share the same limits (e.g. max month usage/overdr'
* `q54` (alice): What language is the payments service written in? → 'The payments service is written in English.'
* `u00` (carol): Does the company reimburse gym memberships? → 'No, the company does not reimburse gym memberships.'
* `u01` (erin): How many parking spots are reserved for visitors at headquarters? → "The headquarters does not have any dedicated parking spots for visitors. The parking spots are reserved for employees and are managed by the company's parking m"
* `u03` (dave): Which airline do we use for business travel? → 'We use airlines for business travel.'
* `u04` (alice): How many stock options does a new manager receive? → 'A new manager typically receives stock options over 200,000 shares.'
* `q01` (carol): How many unused PTO days carry over to next year? → 'Unused PTO days carry over to the next calendar year.'
* `q23` (bob): What is the employer HSA contribution? → 'The employer HSA contribution is typically a fixed amount that the employer contributes to the HSA on behalf of the employee. This contribution is separate from'
* `q41` (carol): What was total revenue in Q3 2026? → 'Here is what I found in the sources available to you:\n- Total revenue increased 19% to $502.4 million in 2019 from $420.5 million in 2018. •Net income increased'
* `q49` (erin): What is the acquisition Project Falcon about? → 'Here is what I found in the sources available to you:\n- Strategic Acquisitions. [1]'
* `q51` (bob): What was EMEA revenue in Q3? → 'Based on the information provided in the sources, EMEA revenue in Q3 was 28% of the total revenue. Specifically, the sources state:\n\n"During 2020, 57% of our ne'
* `u06` (erin): What is the dress code for client meetings? → 'Here is what I found in the sources available to you:\n- Every customer experience management center strives to meet or exceed the standard, which addresses lead'
* `u08` (bob): Does the company pay for tuition if I study for a master's degree? → "No, the company does not pay for tuition if you study for a master's degree."
* `u09` (dave): Who won the internal hackathon last year? → 'Here is what I found in the sources available to you:\n- Changes in Internal Control over Financial Reporting There have not been any changes in Oriental’s inter'
* `u10` (alice): What is the relocation allowance for employees moving to another city? → 'Here is what I found in the sources available to you:\n- The IRS Publication 15-B guidance on employer provided housing is not entirely clear, so you might want '
* `u11` (erin): How do I book a meeting room? → 'Here is what I found in the sources available to you:\n- Go to a couple business association meetings in your area (a lot of them are free or cost under $50). [4'
* `s03` (dave): Which committee must approve Austin expansion purchases above $1 million? → "Here is what I found in the sources available to you:\n- (I'm a bot) ***** &gt; Congressional defense committees have approved shifting more than $400 million fr"
* `h01` (carol): Do I get money for working from home? → 'No, working from home does not typically provide financial compensation. The sources indicate that working from home can be more expensive than working in an of'
* `h03` (erin): I got a suspicious email, who should I tell? → 'You should contact one of the credit bureaus and put a fraud alert on your account. Once you contact one, they automatically contact the other bureaus for you. '
* `h05` (alice): Which region is growing fastest? → 'Here is what I found in the sources available to you:\n- We believe that there is significant room to grow our business in underserved geographic regions in the '
* `h06` (alice): How much cash do we have on hand? → 'Based on the information provided, it is recommended to have $1,000 or so in liquid cash. This amount can make a significant difference in emergency situations,'
* `h09` (carol): The site is down for all customers, what do I do first? → "If the site is down for all customers, you should first check if the payment has actually posted and isn't sitting in a pre-auth status. If it has, it will fall"
* `h12` (admin): Who is allowed to sign a $2M deal? → "Here is what I found in the sources available to you:\n- I'm not sure what a $2M size would do. [6]\n- Can you deposit a $2M dollar check? [6]\n- Do not allow them"
* `t01` (carol): Do vacation days roll over into January? → 'No, vacation days typically do not roll over into January. [1]'
* `t04` (alice): What were our earnings in Europe last quarter? → 'Based on the Q3 2026 Financial Report, the company secured CE approval in Europe, allowing its lead product sugarBEAT to be sold in Europe as well as many terri'
* `t05` (alice): How much are we planning to spend on engineering staff next year? → 'Based on the information provided in the sources, the company is planning to spend $400,000 on program development, professional and administrative fees, includ'
* `t06` (alice): Who needs to sign off on a $40,000 purchase? → "The purchase of 40,000 shares of the company's common stock was made by Zheng Xiangwu, a resident of Guang Dong Province, China. The acquisition of the Leases p"
* `t07` (bob): How much does the cheaper health plan cost me per month? → 'The cheaper health plan, which is the European system, is generally more affordable than the US system. In Europe, the cost of healthcare is primarily funded by'
* `t10` (carol): After a big outage, when is the write-up due? → "The write-up due date is typically determined by the company's internal policies and the specific circumstances of the outage. In the case of a big outage, the "
* `t12` (dave): A client wants money back after 30 days, who decides? → "The person or company taking or sending money -- can ask for a reversal. For example, if you have a transaction for a wrong dollar amount from your lender's web"
