# Answer cache: reuse an answer only for people who could have computed it

People ask the same things: how many days off, who approves a discount, what last quarter's revenue was. With an
LLM, each answer takes seconds. The answer cache reuses an earlier, already-checked answer for a repeated or
reworded question, **but only for someone who can read exactly the same documents**. It is emptied when a document
they could read changes.

![A reworded question answered from the cache: the input guard still ran, retrieval and generation did not](screenshots/answer_cache_chat.png)

## Where it sits

```mermaid
stateDiagram-v2
    [*] --> input_guard
    input_guard --> refuse: blocked
    input_guard --> answer_cache
    answer_cache --> [*]: hit (sources checked again)
    answer_cache --> contextualize: miss
    contextualize --> route
    route --> retrieve
    retrieve --> generate
    generate --> output_guard
    output_guard --> cache_store
    cache_store --> [*]
```

The **input guard runs first on every request**. An injection attempt that contains a cached question is blocked
and audited as usual; the cache is never asked. A hit still writes the conversation and the audit row, so analytics,
feedback, retention and erasure work the same.

## The safety rules

| Rule | Why |
|---|---|
| The key is the **retrieval scope** (readable departments, clearance, temporary grants), whether web search is on, and the answer settings (model, embedder, thresholds) | two people share an answer only if retrieval would have searched the same documents for both. A grant, a clearance or a department change gives a different key. Tested: Dave (sales) never gets Alice's finance answer; someone with exactly Alice's access does |
| Each department has a **change counter**, bumped *after* the index changed (upload, new version, restore, reclassify, delete, sync). An entry records the counters of every department in its scope, read at the *start* of the request | an answer computed while a document was changing is never served (tested with a change in the middle of a request). Restricted-term changes bump a global counter |
| On every hit, **each cited document is checked again**: it must exist, be the current version, and be readable by this person | a second line of defence if invalidation were ever missed (tested by changing a classification behind the cache's back) |
| A **follow-up** is matched only as the **standalone question** it was rewritten into, and stored only when its answer can't depend on the conversation (offline: the extractive answerer and the calculator never read it). An LLM answer to a follow-up reads the conversation, so by default it is not stored. With `ANSWER_CACHE_LLM_FOLLOWUPS=true`, a follow-up the rewrite changed is answered by the LLM **from the standalone question alone** and stored; one about the previous answer itself ("make it shorter", "put that in bullets", "what do you mean?") or left unchanged by the rewrite keeps the conversation and is not stored | "And how many carry over?" means one thing after a PTO question and another after a runbook question: the standalone question carries the subject, so they never share an answer (tested) |
| Stored only for **internal or direct** answers, **no security event**, **no personal data** in the question | web results are live; quarantined context and blocked output must be logged each time; a question with an email or phone number would be kept as personal data |
| **Strict matching** of rewordings (below) | embeddings alone confuse "above 15 %" with "below 15 %" |
| A **thumbs-down** on a reused or original answer evicts it | a wrong answer is not repeated to others |
| Entries **expire** (24 h by default) and are purged in the background; an **erased person's** questions are deleted | questions are personal data ([PRIVACY.md](PRIVACY.md)) |

What the asker sees is only *that* the answer was reused and how it matched, never who asked before or when. The
response time still shows that someone with the same access asked something similar. If that is too much for your
organisation, set `ANSWER_CACHE_SHARING=user` to keep entries per person, or `ANSWER_CACHE=false`.

## Matching reworded questions

Two questions are the same when, after normalising the wording, they ask about the same things:

- numbers and codes (Q3, L5, FY2027, 15 %) are identical;
- negation is the same ("not", "never", "can't");
- every other content word is the same word or a listed synonym ("PTO" = "paid time off", "new hires" = "new
  employees", "biggest" = "largest", "salary" = "pay"). Opposites are never synonyms;
- their sentence embeddings are close (cosine ≥ `ANSWER_CACHE_MIN_SIMILARITY`, 0.8).

Case, punctuation, word order, word endings and filler ("Hi, can you tell me…, please?") don't matter. The rule
leans strict: a missed reuse costs one normal answer; a wrong reuse is a wrong answer.

Measured on 60 labelled pairs (`eval/cache_pairs.jsonl`: 20 rewordings, 40 look-alikes such as above/below,
Q2/Q3, Acme/Initech, L5 engineer/L5 designer) with bge-small:

| | rewordings reused | look-alikes wrongly reused |
|---|---:|---:|
| embedding similarity ≥ 0.8 alone | 19/20 | **33/40** |
| the strict rule | 16/20 | **0/40** |

The 4 misses are real rewordings with a word the rule can't equate ("paste" vs "put", "unused" left out).

## Checked against the golden set

`python -m scripts.answer_cache_check` asks every golden question as written and reworded four ways (710
questions) with the cache on, then once more mid-conversation (after the same user's previous question and answer),
and compares against the answer computed without the cache for the same conversation:

- 528 of 710 answered from the cache, 138 computed and stored (the rest are refusals and blocked attacks, never
  stored);
- mid-conversation: **94 of 142 reused** (before follow-up matching: 0, every question after the first was
  computed again), 44 stored;
- **0** reused answers differ from the uncached answer;
- **0** citations from a document the asker can't read.

## Load test, before and after

`scripts/load_test.py --reword-share 0.3`: the 6 demo users ask golden questions in a loop, 30 % reworded on the
surface, 10 % prompt-injection attempts. One API process, client and server on one 4-core machine, each run starting
with an **empty** cache. Raw results: `backend/eval/results/answer_cache/`.

**With a free local LLM** (Qwen2.5-1.5B on llama.cpp, CPU, 4 parallel slots), 120 s per level:

| users | without cache: req/s, p50 | with cache: req/s, p50 | answers reused | attacks blocked |
|---:|---|---|---:|---|
| 1 | 0.12, 9.7 s | **0.27, 4.4 s** | 13 of 34 | 2/2, 3/3 |
| 4 | 0.18, 21.3 s | **0.81, 61 ms** | 77 of 115 | 2/2, 12/12 |

A reused answer took 28–60 ms against 7–21 s computed. In 4 minutes from cold, the cache saved about 20 minutes of
answering time.

**Offline mode** (no LLM, extractive answers), 40 s per level:

| users | without cache: req/s, p50, p95 | with cache: req/s, p50, p95 | attacks blocked |
|---:|---|---|---|
| 1 | 20.4, 50 ms, 61 ms | **31.0, 31 ms, 42 ms** | 83/83, 128/128 |
| 4 | 30.4, 131 ms, 188 ms | **47.2, 77 ms, 152 ms** | 117/117, 173/173 |
| 8 | 30.7, 233 ms, 474 ms | **53.5, 127 ms, 288 ms** | 116/116, 196/196 |

Offline answers are already fast, so the gain is smaller (+52 % to +75 % throughput). What a hit still costs is the
part that must run: sign-in, the input guard, and writing the conversation and the hash-chained audit row. No
request failed in either run.

The golden set is small (117 questions), so the hit rate here (64 % with the LLM after 4 minutes, 94 % offline) is
higher than a real workload's. The latency of a hit and the cost of a miss don't depend on that.

## Admin view

![Answer cache on the Analytics page](screenshots/answer_cache_card.png)

The Analytics page shows the share of cacheable questions reused, the median time reused vs computed, the time
saved, and how many answers are held. Admins (`manage_all_departments`) can **clear** it (audited).

| Method | Path | |
|---|---|---|
| GET | `/api/admin/cache?days=7` | stats (`view_audit`) |
| DELETE | `/api/admin/cache` | remove every entry (`manage_all_departments`), audited `answer_cache_cleared` |

## Settings

| Variable | Default | |
|---|---|---|
| `ANSWER_CACHE` | `true` | turn the cache on or off |
| `ANSWER_CACHE_TTL_HOURS` | `24` | how long an answer is reused |
| `ANSWER_CACHE_MIN_SIMILARITY` | `0.8` | embedding agreement needed for a reworded match |
| `ANSWER_CACHE_SHARING` | `scope` | `user` keeps entries per person |
| `ANSWER_CACHE_MAX_ENTRIES` | `20000` | the newest are kept |
| `ANSWER_CACHE_LLM_FOLLOWUPS` | `false` | with an LLM: answer rewritten follow-ups from the standalone question alone, so they can be stored and reused. The answer then depends on the rewrite being right, which is why it is opt-in |

Entries live in the database, so every replica sharing it shares the cache, and the counters keep it consistent
across replicas.

## Tests

26 tests (`backend/tests/test_answer_cache.py`):

- look-alikes never match, even at similarity 0.99, and rewordings do;
- reuse with only the input guard and the cache in the trace;
- sharing only within one scope: other departments, grants, clearance and web search change it; per-user mode;
- injection checked before the cache;
- what is never stored;
- invalidation per department, for company-wide documents and for restricted terms;
- an answer computed during a change is never served;
- every hit is checked again;
- expiry;
- through the API: no entry id exposed, freshness still added, thumbs-down eviction, erasure count, admin stats
  and clear permissions.
