# Architecture

## Components

```
React UI (Vite, TS) ──HTTPS/SSE──► nginx (CSP, SSE proxy) ──► FastAPI ──► Redis (shared rate limits / lockout)
   httpOnly session cookie + CSRF header                      │
         ┌────────────────────────────────────────────────────┤
         ▼                                                    ▼
  LangGraph agent ◄── Services container ──► SQLite (users, chats, hash-chained audit, feedback, restricted terms)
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
    input_guard --> contextualize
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
    output_guard --> [*]
```

| Node | What it does | LLM mode | Offline mode |
|---|---|---|---|
| `input_guard` | length limit, injection detection (rules + classifier), secret redaction in the query | + LLM judge for the grey zone | rules + classifier |
| `contextualize` | rewrites follow-ups ("and for APAC?") into standalone questions using the last N turns | fast model, JSON | pronoun/ellipsis heuristic |
| `route` | `internal` / `web` / `hybrid` / `direct` | fast model, JSON, with reason | keyword router (internal terms, recency/public cues) |
| `retrieve` | RBAC-filtered hybrid search, RBAC re-check, quarantine, relevance grading | fast-model grader | calibrated lexical + dense relevance |
| `rewrite` | keyword-rich reformulation when nothing relevant was found (bounded) | fast model | synonym expansion |
| `web_search` | egress DLP → Tavily/snapshot → quarantine → grading | – | offline snapshot |
| `generate` | grounded answer with `[n]` citations, canary in the system prompt | main model | extractive answerer (lexical + sentence-level semantic scoring) |
| `output_guard` | canary/echo/restricted-term block, redaction, citation check, grounding | – | – |

Every node appends to `trace` (shown in the UI) and to `events` (security events, written to the audit log).
`stream()` yields node updates, which the API forwards as SSE `step` events.

**Routing safety.** When the router chose `internal` *because the question names internal terms*, an empty result
does **not** fall back to the web. That rule stops "What was Q3 revenue?" from being answered from a public website
for a user who isn't allowed to see the internal report.

## Ingestion

```
upload → validate (ext, size, magic bytes, zip-bomb) → sha256 dedupe (per department)
       → parse (Docling → LlamaParse → pypdf | DOCX | XLSX/CSV | MD)
       → sections with heading paths, tables as "col: value" rows, PDF line reflow
       → chunk (180 words, 35 overlap; table chunks repeat the table name and header)
       → injection scan per chunk (flag, don't drop)
       → embed (dense passage embedding + BM25 sparse) → Qdrant upsert (uuid5 ids)
       → DB row (rolled back from the index if the DB write fails) → raw file kept
```

Each chunk's payload holds `doc_id, department, classification, classification_level, title, filename, page,
section, context_header, injection_flag`. Payload indexes exist on department, classification level and doc id.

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
generates text that isn't in a source.

An optional cross-encoder (`RERANKER_MODEL`, fastembed ONNX) can add a third term, `0.7·cross + 0.3·lexical`, to both
the grader and this score. It is off by default because it measured no gain on this corpus
([EVALUATION.md](EVALUATION.md)).

## Injection detector

`InjectionDetector.scan` builds de-obfuscated views of the input: NFKC, zero-width characters stripped, leetspeak
undone, spaced or separated letters joined, base64 decoded. On these views it runs:

1. **58 weighted rules** in 8 categories, giving a rule risk. A rule can carry an `unless` context, such as
   reported speech, in which it doesn't fire.
2. **A hashed n-gram logistic regression** (max over the views), averaged with **a logistic-regression head on the bge
   embedding**. The head is used only when the running embedder is the one it was trained on.
3. **Tiered policy.** Rule evidence blocks at a risk of 0.6 or more. Classifier-only evidence needs 0.65 or more.
   Anything in the grey zone goes to the LLM judge when one is configured.

Weights ship as JSON, so no pickle is loaded and they can be reviewed in a diff. Training:
`scripts/train_injection_classifier.py`. Benchmark: `scripts/benchmark_injection.py`.

## API surface

| Method | Path | Notes |
|---|---|---|
| POST | `/api/auth/login` (`session: "cookie"` or `"bearer"`) · GET `/api/auth/session` · GET `/api/auth/me` · POST `/api/auth/logout` | cookie mode returns a CSRF token; logout revokes all tokens and clears the cookie |
| POST | `/api/chat` · `/api/chat/stream` (SSE) | `start` / `step` / `token` / `final` / `error` events |
| GET/DELETE | `/api/conversations[/{id}]` | owner-scoped |
| POST | `/api/feedback` | 👍/👎 per message, owner-checked |
| GET/POST/DELETE | `/api/documents` | listing filtered by `can_read`; upload/delete need `can_manage` |
| GET/POST | `/api/admin/audit`, `/audit/verify`, `/stats`, `/users`, `/restricted-terms` | admin only; `/audit/verify` checks the hash chain |
| GET | `/health`, `/ready`, `/metrics`, `/api/config` | readiness reports the indexed chunk count |
