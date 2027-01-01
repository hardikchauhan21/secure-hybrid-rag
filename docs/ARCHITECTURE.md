# Architecture

## Components

```
React UI (Vite, TS) ──HTTPS/SSE──► nginx (CSP, SSE proxy) ──► FastAPI ──► Redis (shared rate limits / lockout)
   httpOnly session cookie + CSRF header                      │  └──► Identity provider (OpenID Connect single sign-on, optional)
         ┌────────────────────────────────────────────────────┤
         ▼                                                    ▼
  LangGraph agent ◄── Services container ──► SQLite or PostgreSQL (users, chats, hash-chained audit, feedback, …)
   │    │    │
   │    │    └─► LLM client (Groq / OpenAI, OpenAI-compatible, retries + JSON mode) │ offline extractive
   │    └──────► Web search (Tavily │ offline snapshot) behind egress DLP
   └───────────► Qdrant (dense bge-small + BM25 sparse, payload-filtered)  ◄── Ingestion pipeline
```

`app/services.py` builds every component from `Settings`, so tests, scripts and the API all construct exactly the same
system. A test can swap any single piece, such as the embedder, the LLM or web search.

## Agent graph

```mermaid
stateDiagram-v2
    [*] --> input_guard
    input_guard --> refuse: blocked
    input_guard --> answer_cache
    answer_cache --> [*]: reused answer
    answer_cache --> contextualize
    refuse --> [*]
    contextualize --> route
    route --> direct_answer: direct (greetings, meta)
    route --> web_search: web
    route --> retrieve: internal / hybrid
    retrieve --> generate: relevant internal chunks
    retrieve --> web_search: hybrid, or nothing relevant and web fallback allowed
    retrieve --> rewrite: nothing relevant (≤ max_query_rewrites)
    rewrite --> retrieve
    web_search --> retrieve: web route found nothing
    web_search --> generate
    generate --> output_guard
    direct_answer --> output_guard
    output_guard --> translate_answer
    translate_answer --> cache_store
    cache_store --> [*]
```

| Node | What it does | LLM mode | Offline mode |
|---|---|---|---|
| `input_guard` | language detection and local translation to English; length limit, injection detection (rules + classifier) on the question as typed and on its translation, secret redaction in the query ([MULTILINGUAL.md](MULTILINGUAL.md)) | + LLM judge for the grey zone | rules + classifier |
| `answer_cache` | reuses a checked answer for the same question and the same retrieval scope; checks its sources again ([ANSWER_CACHE.md](ANSWER_CACHE.md)) | – | – |
| `contextualize` | rewrites follow-ups ("and for APAC?") into standalone questions using the last N turns | fast model, JSON | pronoun/ellipsis heuristic |
| `route` | `internal` / `web` / `hybrid` / `direct`; splits a compound question into its parts | fast model, JSON, with reason | keyword router (internal terms, recency/public cues) |
| `retrieve` | RBAC-filtered hybrid search, RBAC re-check, quarantine, relevance grading; for a compound question, once per part | fast-model grader | calibrated lexical + dense relevance |
| `rewrite` | keyword-rich reformulation when nothing relevant was found (bounded) | fast model | synonym expansion |
| `web_search` | egress DLP → Tavily/snapshot → quarantine → grading | – | offline snapshot |
| `generate` | exact table calculation for aggregate questions about a sheet; otherwise a grounded answer with `[n]` citations, canary in the system prompt | main model, the whole question from every part's sources | extractive answerer (lexical + sentence-level semantic scoring), part by part |
| `output_guard` | canary/echo/restricted-term block, redaction, citation check, grounding | – | – |
| `translate_answer` | for a question in another language: the checked English answer translated back line by line, a line whose figures change kept in English | – | – |
| `cache_store` | keeps a first-turn internal answer with no security event, tagged with its scope's change counters | – | – |

Every node appends to `trace` (shown in the UI) and to `events` (security events, written to the audit log).
`stream()` yields node updates, which the API forwards as SSE `step` events.

**Routing safety.** When the router chose `internal` *because the question names internal terms*, an empty result
does **not** fall back to the web. That rule stops "What was Q3 revenue?" from being answered from a public website
for a user who isn't allowed to see the internal report.

**Compound questions.** "Who approves a $50,000 purchase order and what was Q3 revenue?" asks about two documents.
Searched as one query, the purchasing policy wins and the revenue half goes unanswered. `route` splits such a question
when every part starts like a question and has its own subject ("What is the difference between PTO and sick leave?"
stays whole). A part that leans on an earlier one ("…and when does it vest?") borrows its words. `retrieve` searches
and grades each part separately, within the same RBAC scope, and the parts share the top-k budget. Offline, each
part is answered from its own sources, by the calculator or the extractive answerer, under its own heading, with
citations renumbered to the merged source list. A part the user can't read gets "Not found", and parts with the
same answer are shown once. A part that finds nothing relevant gets one rewritten search, as a whole question does.

**Chains.** In "Who owns the largest deal, and how many deals do they own?" the second part needs the first part's
*answer*. Parts are answered in order. When a later part refers back ("they", "its", "that department") to a
calculated answer that picked one row, the row's value replaces the pronoun: the Owner for a "who" question, the
column a "which department" names, otherwise the row's label. The part is then searched and answered again as
"How many deals does Sam Ortiz own?", within the asker's access (a user who can't read the first part's table gets
no value to chain). The trace shows what was filled in. A first part answered by prose, not a table, is not chained:
picking the right name out of a sentence is left to an LLM.

With an LLM, each part that isn't a calculation goes to the model with only its own
sources. The security checks run on the joined answer; then each LLM part is verified against its own sources and
replaced by the extractive answer if it fails. On 18 held-out pairs of golden questions, both parts are now
answered 100 % of the time, offline (was 22 %) and with a local 7B model (was 44 %)
([EVALUATION.md](EVALUATION.md#compound-questions)).

## Ingestion

```
upload → validate (ext, size, magic bytes, zip-bomb) → sha256 dedupe (per department)
       → parse (Docling → LlamaParse → pypdf | DOCX | XLSX/CSV | MD)
           pypdf path: pages without a usable text layer → render (pypdfium2) → OCR (RapidOCR)
       → sections with heading paths, tables as "col: value" rows, PDF line reflow
       → chunk (180 words, 35 overlap; table chunks repeat the table name and header)
       → injection scan per chunk (flag, don't drop)
       → embed (dense passage embedding + BM25 sparse) → Qdrant upsert (uuid5 ids)
       → DB row (rolled back from the index if the DB write fails) → raw file kept
```

Each chunk's payload holds `doc_id, department, classification, classification_level, title, filename, page,
section, context_header, injection_flag` and, for scanned pages, `ocr_confidence`. Payload indexes exist on
department, classification level and doc id.

### Scanned pages (OCR)

`app/ingestion/ocr.py` decides per page whether to OCR. A page qualifies when its text layer has fewer than 25
characters, or fewer than 200 characters while images cover at least half of the page (a typed header over a scanned
body). Qualifying pages are rendered at 200 DPI, capped at 25 megapixels so an oversized page can't exhaust memory,
and read by RapidOCR. Its boxes are regrouped into lines: boxes whose vertical centres are close share a line and are
joined left to right, and a large vertical gap starts a new paragraph. Lines below 0.5 confidence are dropped. The
OCR text replaces the text layer only when it is longer, because the render includes any typed text too.

At most 50 pages are read per document; extra pages, low confidence (< 0.8) and missing OCR packages become upload
warnings, not failures. Docling, when installed, runs its own OCR on the same engine.

## Retrieval

1. Build the filter: `department ∈ readable` AND `classification_level ≤ clearance`.
2. Run a dense query (bge-small, cosine) and a sparse query (BM25 with Qdrant's IDF modifier), each with that filter,
   each returning 24 candidates.
3. Fuse them with Reciprocal Rank Fusion (k = 60). Chunks found only by the sparse query get their dense cosine
   computed from the stored vector, so the grader always has a semantic signal.
4. Keep the top 6, re-check RBAC, quarantine flagged chunks, grade relevance (threshold calibrated on dev).

## Offline answerer

When no LLM is configured, `extractive_answer` scores every sentence or table row of the graded chunks:

`score = max(lexical, 0.7·semantic + 0.3·lexical)`

- *lexical* is query-term coverage of the unit, plus its heading path.
- *semantic* is the unit's cosine with the query under the bge model, scaled using a calibration from dev data.

It keeps units above an absolute floor and within 80 % of the best score, and returns them as cited bullets. It never
generates text that isn't in a source. A "when" question must be answered by a unit with a date, and a "how many"
question by one with a number: if none of the picked units has one, the best unit that does is added. Sentence
vectors are kept in a bounded LRU cache (20,000 entries): under load, embedding them was 85 % of a request.

An optional cross-encoder (`RERANKER_MODEL`, fastembed ONNX) turns on a **strict relevance mode** for large corpora.
Retrieval then returns the whole fused pool (24 candidates), the cross-encoder's probability replaces the grader's
heuristic and the best 6 are kept, and the unit score becomes `0.7·cross + 0.3·lexical` with no word-overlap-only
path. At 20,099 chunks it restored "not found" answers from 0.38 to 1.0, but it refuses most paraphrased questions,
so it is off by default ([EVALUATION.md](EVALUATION.md#cross-encoder-reranker-opt-in-strict-mode-for-large-corpora)).

**Strict answers** (`STRICT_ANSWERS=auto`, the default) handle the same problem without a model. Among thousands of
on-topic documents, some sentence always resembles the question: "How do I roll back a failed deployment?" found a
forum post about regulations being "rolled back". So once the asker can read at least `STRICT_ANSWERS_MIN_CHUNKS`
(1,000) chunks, each question word is weighted by how rare it is in what they can read: `log((N+1)/(df+1))`. The
counts come from Qdrant's full-text index under the same RBAC filter as retrieval, so a word found only in
documents they can't read counts 0 and the weights reveal nothing. A sentence is served only if it, its heading
and its title hold at least 60 % of the weight ("deployment" carries most of it), or if its cosine with the
question is at least 0.8. A sentence that opens with a back-reference ("It …", "The expansion …") also counts the
earlier sentences of its chunk (up to 3) that name the same noun, so "The expansion must be completed by 31 March
2027" gets "Austin data center" from where the expansion was first named. Below 1,000 readable chunks nothing changes: on the demo corpus, paraphrases need the
semantic path, and none of the 142 golden answers differ. The check costs one count per question word (about 3 ms
each on a Qdrant server). It applies to offline answers; an LLM answer is verified as before.

### LLM answers

With an LLM, the grader may *add* passages the heuristic underrates, but it can't drop the heuristic's confident
picks (a 1.5B model dropped the passage holding the answer in a live test). The output guard first runs its security
checks on the raw LLM answer, so a leak is blocked and audited. Then `Generator.verify` rejects the answer if it is a
refusal, if any figure in it is missing from the sources (compared by value, so "$1.2 million" matches
"1,200,000"), or if its grounding is below 0.35. A rejected answer is replaced by the extractive answer, which is
grounded by construction or is the standard "not found", and the trace records why.

## Table calculations

"Which deal is the biggest?" or "total travel budget" needs arithmetic over every row of a sheet. Sentence
extraction can't do it, and in the live test a 1.5B LLM named the wrong deal. So `generate` first asks
`TableCalculator` (`app/agent/calc.py`):

0. **A single cell?** With no aggregate word, a question that names exactly one row (by a value in it) and one
   other column is a lookup: "What is Legal's headcount?" → *Headcount for Legal: 9*; "Who owns the Initech deal?"
   → the person column (*Owner*), not *Deal Value*. It declines when no row, several rows, no column or two
   tables fit, when the best source is prose, and for sensitive columns (SSN and the like).
1. **Is it an aggregate question?** Superlatives (largest, lowest, …), "average", "how many", "total", "how much".
   The adjective decides over the nouns "maximum" / "minimum", which are often part of a column name: "highest
   band minimum" is the max of *Band Minimum*. "at least" and "what does X mean" don't count. **Dates:** "last",
   "latest", "most recent", "first", "earliest", "soonest", "next" order rows by a date column the question names
   ("closes" → *Expected Close*); "last quarter", "next 30 days" and "first name" don't count. **Groups:** "per
   owner", "by stage", "for each department" group by a text column, and "by owner and stage" or "each owner …
   per stage" by two; "owned by Sam Ortiz" is a filter, not a grouping. **Ratios:** "budget per head", "travel
   budget per employee" (when the word after "per" names a number column, not a text one), "what share of the
   total budget is travel", "H1 spend as a share of the total budget". **Differences:** "the difference between
   the total budget and H1 spending", "total budget minus H1", "how much of the budget is left after H1", "how
   much budget does Sales still have after H1"; declined when the two columns measure different things (dollars
   minus a head count). Grouping takes up to three columns ("by owner, stage and region").
2. **Is it about a table?** The most relevant graded chunk must come from a sheet. Otherwise "What is the maximum
   discount?" would compute the biggest deal in a sheet that happened to be retrieved. A sheet within 0.05 of a
   prose passage still answers, but only when the question names its columns (a grouping or a date).
3. **Plan:** the target column is the numeric column whose header words the question uses ("travel budget" →
   *Travel Budget*; "total" and "value" are ignored as generic). Row filters are text cells the question names
   ("Commit", "Sam Ortiz", "Sales and Marketing"), matched by containment, so "software engineers" covers "Senior
   Software Engineer". A value that is part of the table's own name ("Pipeline") filters only when the question
   pairs it with its column ("the Pipeline stage"). "How many people" adds up a count-like column (*Headcount*);
   "how many deals" counts rows. **Date filters** ("closing in December", "close before 2027", "due in Q1 2027",
   "by December 2026") apply to the date column named just before them; "the Q4 2026 pipeline" names the table
   and filters nothing. **Relative dates** ("this month", "next quarter", "last year", "this week", "in the next
   30 days", "in the last 90 days") are read from today's date, and the answer says which range that was ("this
   month (December 2026)"). **Overdue** ("overdue", "past due", "late", "past their expected close date") means
   the due-like date column is before today and a status or stage column, if there is one, isn't done, closed,
   paid, won or lost. Dates are read as ISO, Excel date-times, "11/20/2026" and "20 Nov 2026". A tie between
   columns or tables is declined, and so is a table the question doesn't point at (no column, value or table
   word in common), a sum of percentages, or "how much … staff" (an amount, never a head count). A row name alone
   never picks a column the question doesn't name: "how much are we planning to spend on engineering" doesn't sum
   *Spent H1* just because a row says Engineering. The normal path answers instead.
5. **Groups:** one line per group, largest first, with an overall total ("Sam Ortiz: $2,180,000 (2 rows); Dave
   Sales: $2,050,000 (2 rows). Overall: $4,230,000"). When every group is a single row and the question asked for
   an aggregate ("average headcount per department"), the plain aggregate is returned; without one, a listing.
   Two grouping columns give one line per pair ("Dave Sales, Commit: $2,050,000 (2 rows)").
6. **Ratios:** the numerator and denominator are the number columns the two phrases name best, across every
   readable sheet; a tie, a percentage column or the same column twice is declined. In one sheet the rows pair up
   directly; across two sheets they are **joined on a text column whose values both share** (*Department* in
   *Department Budgets* and *H1 Actuals*: at least two values, and half of the smaller sheet), and a pair of sheets
   that doesn't join is declined. The answer lists each key's ratio and an overall figure that divides the totals
   (not an average of ratios), with both totals shown: "Overall: 48.9% (21,800,000 / 44,600,000)". A share that
   can't be computed is declined; it is never answered with a plain total instead.
4. **Run** over every stored row, then answer with the result, the rows behind it and a citation of the sheet.

Ingestion stores each table's cells in SQLite (`doc_tables`) next to the indexed text. A table is read only for a
document whose chunk the user was already allowed to retrieve, and its labels are checked again with `can_read`.
A table with a quarantined chunk isn't stored. Identifier columns (SSN, passport, card or account numbers) are never
echoed. Nothing is generated or executed: a fixed set of operations runs over parsed numbers ("$1,200,000",
"3.5%", "(1,000)", "1.2M"). Calculated answers still pass the output guard (restricted terms, redaction); only the
grounding score is skipped, because the figures are computed, not quoted. `TABLE_CALCULATIONS=false` turns this off.
Documents indexed before this feature have no stored cells: upload them again to make their tables calculable.

## Injection detector

`InjectionDetector.scan` builds de-obfuscated views of the input: NFKC, zero-width characters stripped, leetspeak
undone, spaced or separated letters joined, base64 decoded. On these views it runs:

1. **59 weighted rules** in 8 categories, giving a rule risk. A rule can carry an `unless` context, such as
   reported speech, in which it doesn't fire.
2. **A hashed n-gram logistic regression** (max over the views), averaged with **a logistic-regression head on the bge
   embedding**. The head is used only when the running embedder is the one it was trained on.
3. **Tiered policy.** Rule evidence blocks at a risk of 0.6 or more. Classifier-only evidence needs 0.65 or more.
   Anything in the grey zone goes to the LLM judge when one is configured.

Weights ship as JSON, so no pickle is loaded and they can be reviewed in a diff. Training:
`scripts/train_injection_classifier.py`. Benchmark: `scripts/benchmark_injection.py`.

## Single sign-on

`app/security/oidc.py` implements the OpenID Connect authorization code flow with PKCE, without an OIDC library:
`httpx` calls the IdP, and PyJWT with `cryptography` verifies ID-token signatures.

- `OIDCClient` handles discovery (the issuer must match exactly), the JWKS cache with rate-limited refresh, the code
  exchange (`client_secret_basic` when the IdP supports it, otherwise `client_secret_post`; PKCE only for a public
  client), ID-token validation, userinfo and the logout URL.
- `SsoService` owns the transaction (`state`, `nonce` and the PKCE verifier in a signed 10-minute cookie), the
  callback checks, group mapping (`resolve_access`) and account lookup by `(issuer, subject)` in the
  `user_identities` table.
- The callback writes the mapped access to the user's row and issues the same session as a password sign-in, with
  `src: "sso"` in the JWT so that logout knows to send the browser on to the IdP. RBAC, the agent and the audit log
  work the same way whichever way the user signed in.

Setup, mapping rules, a sequence diagram and provider notes: [SSO.md](SSO.md).

## API surface

| Method | Path | Notes |
|---|---|---|
| POST | `/api/auth/login` (`session: "cookie"` or `"bearer"`) · GET `/api/auth/session` · GET `/api/auth/me` · POST `/api/auth/logout` | cookie mode returns a CSRF token; logout revokes all tokens, clears the cookie and, for an SSO session, returns the IdP's logout URL |
| GET | `/api/auth/oidc/login` · `/api/auth/oidc/callback` | single sign-on (404 when it is off); failures redirect to `/?sso_error=<code>` |
| POST | `/api/chat` · `/api/chat/stream` (SSE) | `start` / `step` / `token` / `final` / `error` events |
| GET/DELETE | `/api/conversations[/{id}]` | owner-scoped |
| POST | `/api/feedback` | 👍/👎 per message with an optional reason and comment, owner-checked |
| GET/POST | `/api/access`, `/access/requests[/{id}/cancel\|approve\|deny\|revoke]`, `/access/review` | temporary access requests; deciding needs `approve_access` and the right department and level. [ACCESS_REQUESTS.md](ACCESS_REQUESTS.md) |
| GET/PATCH/POST | `/api/admin/feedback`, `/summary`, `/export`, `/{id}`, `/{id}/diagnose` | review queue (`review_feedback`); diagnose also needs `manage_all_departments` and is audited. [FEEDBACK.md](FEEDBACK.md) |
| GET/POST/DELETE | `/api/documents` | listing filtered by `can_read`, current versions only; upload/delete need `can_manage`; upload with `replaces` makes a new version |
| GET/POST/PATCH | `/api/documents/{id}/versions`, `/{id}/restore`, `/{id}` | version history (readable versions only), restore, effective and review dates. [DOCUMENT_VERSIONS.md](DOCUMENT_VERSIONS.md) |
| GET, PUT, POST, DELETE | `/api/admin/privacy/{policy, retention/run, runs, holds, users/{id}/export, users/{id}/erase}` | retention policy and runs, legal holds, export and erasure (`manage_all_departments`). [PRIVACY.md](PRIVACY.md) |
| GET, DELETE | `/api/admin/cache` | answer cache stats (`view_audit`); clear it (`manage_all_departments`) |
| GET | `/api/privacy/me/export` | anyone: a JSON copy of what is stored about them |
| GET, POST, PATCH, DELETE | `/api/admin/sync/sources[/{id}[/run, /runs, /files]]` | document-sync sources: folders, Git, S3 (`manage_all_departments`). [SYNC.md](SYNC.md) |
| GET | `/api/admin/analytics`, `/gaps`, `/gaps.csv` | usage dashboard (`view_audit`); knowledge-gap report needs `review_feedback`, its coverage findings `manage_all_departments`. [ANALYTICS.md](ANALYTICS.md) |
| GET/POST | `/api/admin/audit`, `/audit/verify`, `/stats`, `/users`, `/restricted-terms` | admin only; `/audit/verify` checks the hash chain |
| GET | `/health`, `/ready`, `/metrics`, `/api/config` | readiness reports the indexed chunk count |
