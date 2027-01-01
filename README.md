# Enterprise Agentic RAG Copilot — RBAC + Guardrails

[![CI](https://img.shields.io/badge/CI-GitHub%20Actions-blue)](.github/workflows/ci.yml)
![Python](https://img.shields.io/badge/python-3.12%20%7C%203.14-blue) ![React](https://img.shields.io/badge/react-19-61dafb)
![License](https://img.shields.io/badge/license-MIT-green)

A secure internal knowledge assistant. It answers employee questions from **PDFs, spreadsheets, Word documents and
Markdown**. An agent built with **LangGraph** decides whether to use the **internal index (Qdrant hybrid search)** or
**live web search**. **Department and clearance permissions are enforced inside retrieval**, so the LLM never sees text
the user isn't allowed to read. **Prompt injection, indirect injection, PII and data leaks are blocked** by layered
guardrails that were evaluated on held-out red-team sets.

It runs **fully offline with no API keys**: a deterministic extractive answerer, a local embedding model and a bundled
web snapshot. Set one environment variable to use an LLM: a **free local model** (Ollama, llama.cpp, vLLM or any
OpenAI-compatible server, so no data leaves the machine) or **Groq** / **OpenAI**. Set another to use **Tavily** for
live web search.

![Chat with citations and agent trace](docs/screenshots/chat.png)

| Prompt injection blocked | RBAC: same question, different user | Security & audit dashboard |
|---|---|---|
| ![](docs/screenshots/injection_blocked.png) | ![](docs/screenshots/rbac_denied.png) | ![](docs/screenshots/admin_audit.png) |

---

## Highlights

- **Agentic routing (LangGraph).** A 10-node state graph: input guard → follow-up resolution → router (`internal` /
  `web` / `hybrid` / `direct`) → RBAC retrieval → relevance grading → bounded query rewrite → web fallback →
  generation → output guard. Every step is shown to the user in an **agent trace**.
- **Two layers of access control.** The department and clearance filter is pushed **into the Qdrant query**, and then
  **every chunk is checked again** before the LLM can see it. ABAC model: 6 departments × 4 classification levels
  (`public < internal < confidential < restricted`) × roles (`employee`, `manager`, `admin`). Questions about data
  you can't access get exactly the same "not found" answer as questions about nothing, so the copilot doesn't reveal
  that the data exists.
- **Hybrid retrieval.** Dense `BAAI/bge-small-en-v1.5` (fastembed, ONNX on CPU) plus **BM25 sparse vectors** (Qdrant
  IDF modifier), fused with Reciprocal Rank Fusion. Chunks carry a heading path (`Handbook › Benefits › Parental
  leave`), and table rows are rendered as `column: value` text, so spreadsheets can be retrieved row by row.
- **Single sign-on with access from IdP groups.** OpenID Connect (authorization code + PKCE) or **SAML 2.0** with
  Keycloak, Okta, Entra ID, ADFS or any compliant identity provider. **IdP groups map to departments, role and clearance**, re-applied at
  every sign-in; someone in no mapped group gets no account (fail closed). Accounts are bound to the IdP's subject,
  never to an email address, so a reused address can't take over an account. **Back-channel logout** ends a
  copilot session the moment its IdP session ends (only that device, or all of them), and **SCIM 2.0** lets the IdP
  provision and deactivate accounts, ending open sessions at once. With SCIM Groups, moving someone between groups
  at the IdP changes what they can read on their next request. Tested live against **Keycloak** on every CI run
  (51 checks: sign-in, what each user can read, sign-out at both ends, IdP-ended sessions, SCIM deactivation,
  audit) and by 75 tests against a fake IdP that forges tokens, replays callbacks and logout tokens, and mixes up
  issuers. SAML: only signed XML is read (no signature wrapping). With the copilot's own key pair, requests are signed,
  assertions arrive **encrypted** (RSA-OAEP, AES-GCM/CBC; PKCS#1 v1.5 refused) and **single logout** works both
  ways, ending the server-side session, so a copied cookie dies too. Tested live against Keycloak in CI (33 checks
  without a key pair, 55 with: signed requests, encryption, logout started at either end, attacks on a real
  response) and by 50 attack tests. [docs/SSO.md](docs/SSO.md)
- **Temporary access requests.** Someone who gets "not found" can ask for one department, up to one classification,
  for a few days; a manager of that department (only up to their own clearance) or an admin approves. The grant is
  added to the **vector-store filter itself** as an OR clause, applies to the next question without signing in again,
  marks the sources it opened, and ends on its own. Restricted data can never be requested, and earlier answers
  stop being model context once access ends. [docs/ACCESS_REQUESTS.md](docs/ACCESS_REQUESTS.md)
- **Analytics and knowledge gaps.** An admin dashboard built from the audit log: questions per day by outcome,
  "not found" rate, response-time percentiles, attacks blocked by guardrail, feedback trend, by department. The
  **knowledge-gap report** groups unanswered questions by topic with embeddings and ranks them by how many people
  asked ("per diem: 18 people, 5 wordings"). It then checks each topic: no document exists, the askers lack
  access to one that does, or it is answered now. [docs/ANALYTICS.md](docs/ANALYTICS.md)
- **Permission-safe answer cache.** Repeated and reworded questions, including follow-ups once rewritten as standalone
  questions, reuse a checked answer, but only between
  people whose retrieval scope (departments, clearance, grants) is identical; per-department change counters drop it
  when a document changes, and every hit re-checks its sources. Strict matching keeps "discounts above 15 %" from
  reusing "below 15 %" (0 of 40 look-alikes matched; embeddings alone matched 33). With a local LLM at 4 users:
  0.18 → **0.81 req/s**, median 21 s → 61 ms; 0 differences from uncached answers over 852 golden questions
  (710 first questions, 142 mid-conversation, where reuse went from 0 to 94).
  [docs/ANSWER_CACHE.md](docs/ANSWER_CACHE.md)
- **Questions in other languages.** Hindi and Spanish questions are translated to English **on the server** (free
  OPUS-MT models on ONNX Runtime, nothing sent out), answered by the unchanged English pipeline, and the answer
  translated back line by line; a line whose figures would change stays in English. The injection guard scans the
  original *and* the translation. On 58 translated golden questions: Spanish 5 % → **88 %**, Hindi 33 % → **69 %**,
  **76 %** with a glossary of workplace terms, **90 %** when the LLM translates the question (English 90 %);
  translated attacks blocked 16 → 22 and 6 → 21 of 25. A multilingual embedder, the usual
  suggestion, was measured too: it barely helped and cost English 14 points. [docs/MULTILINGUAL.md](docs/MULTILINGUAL.md)
- **Data retention and the right to be forgotten.** Conversations expire per department (HR 60 days, Legal
  kept…), closed access requests and old audit entries too, applied daily with a deletion report per run. **Legal
  holds** stop both retention and erasure. Erasing a person deletes their account, chats, feedback and requests;
  the hash-chained **audit log is never edited**: their entries are masked in every view and left out of analytics,
  and audit retention prunes from the start of the chain with an anchor, so it still verifies. Everyone can download
  their own data. **Documents** expire per department, classification or document type (old versions sooner)
  unless under a **document hold**. **Names inside documents**: the privacy officer finds where a person is named
  (text, tables, old versions, other people's chats) and redacts every mention, without reading the documents;
  suggested nicknames and roles ("Dave", "the VP of Sales") are redacted only where the person is also named. A
  narrow **data protection officer** role runs all of this without reading other departments' documents; one
  setting takes it away from admins (separation of duties). [docs/PRIVACY.md](docs/PRIVACY.md)
- **Automatic document sync.** Keep the index in step with shared folders, Git repositories and S3 buckets. Path
  **rules** decide each file's department and classification (a file no rule matches is skipped, never guessed);
  edited files become new versions, renames keep their document, deleted files leave the index, and a source that
  suddenly looks empty **holds its deletions** until an admin checks it. Preview runs, a schedule with a lease so
  replicas don't collide, credentials never stored. [docs/SYNC.md](docs/SYNC.md)
- **Document versions and freshness.** Uploading a new version takes the old one out of the index, keeps it
  restorable and records **what changed** ("20 days" → "25 days"), shown only to people who can read both versions.
  Every source in an answer shows its version and date. A source past its review date or over a year old is flagged
  **may be out of date**, and when two cited documents disagree about the same rule the answer warns **these sources
  disagree** and marks the newer one: different figures, swapped terms ("managers" / "directors approve",
  "mandatory" / "optional") or a flipped negation by rule, and reworded contradictions, even ones that share no
  words, by an **LLM judge** when an LLM is configured (newest held-out pairs: 5 / 6 caught with a free local 7B
  judge, 0 false alarms; none across the demo corpus). A memo that says it **replaces** a policy is suggested as
  its new version, and someone who manages both confirms it.
  [docs/DOCUMENT_VERSIONS.md](docs/DOCUMENT_VERSIONS.md)
- **Feedback review that closes the loop.** After 👎 the user says what went wrong. Admins get a review queue with
  the question, what the agent actually searched for, the answer, its sources and route, and a **Diagnose** button that
  searches again with the user's access and with full access, to tell a search miss from a wrong answer, a document
  the user isn't allowed to read and a gap in the documents. A reviewed item can be exported as a **regression case**
  that `scripts/evaluate.py --cases` runs as the same user. [docs/FEEDBACK.md](docs/FEEDBACK.md)
- **Exact calculations over spreadsheets.** "Which deal is the biggest?", "total travel budget for Sales and
  Marketing", "Which deal closes last?", "pipeline by owner and stage", "deals closing this month", "budget per head",
  "what share of the budget has been spent in H1" (two sheets joined on *Department*), "how much budget is left
  after H1", "which deals are overdue", "pipeline by owner, stage and region": the copilot plans the
  calculation from the question (operation, column, row and date filters, grouping) and runs it over **every row**
  of the sheet, then answers with the result and the rows behind it. No code is generated or executed, tables are
  only read for documents the user may retrieve, and ambiguous plans are declined. **41 / 41** aggregate questions
  and 10 / 10 denial probes.
- **Questions that ask two things at once.** "Who approves a $50,000 purchase order and what was Q3 revenue?" is
  split into its parts, each searched, answered and verified on its own, within the user's access. On held-out
  pairs of golden questions, both halves are answered **100 %** of the time, offline (was 22 %) and with a free
  local 7B model (was 44 %). **Chains** work too: "Who owns the largest deal, and how many deals do they own?"
  fills in "Sam Ortiz" from the first answer
  ([details](docs/EVALUATION.md#compound-questions)).
- **Document parsing.** Docling → LlamaParse → pypdf fallback chain for PDFs; DOCX headings and tables; XLSX/CSV
  sheets; Markdown sections. Upload hardening: magic-byte checks, zip-bomb limits, size caps, SHA-256 deduplication.
- **Scanned PDFs (OCR) in the default image.** Pages with no usable text layer are rendered with pypdfium2 and read
  with **RapidOCR** (PP-OCR models on ONNX Runtime, shipped inside the wheel: no GPU, no model download). Words are
  regrouped into lines in reading order. Each chunk keeps its OCR confidence, and low-confidence pages raise an upload
  warning. Page count and render size are capped, and OCR text goes through the same injection scan as typed text, so
  instructions hidden in an image are quarantined too.
- **Layered prompt-injection defense.**
  1. 59 rules covering 8 attack categories (including coercion), with variants in English and 8 other languages, run against
     de-obfuscated views of the input (Unicode NFKC, zero-width characters, leetspeak, s p a c e d and
     s-e-p-a-r-a-t-e-d letters, base64).
  2. A **trained ensemble**: logistic regression on hashed word and character n-grams, averaged with a
     logistic-regression head on **bge sentence embeddings**. It is trained on about 9,000 rows from 5 permissively
     licensed public datasets plus enterprise hard negatives, and shipped as JSON weights, so no pickle is loaded.
  3. Tiered fusion: classifier-only evidence needs higher confidence before blocking.
  4. An optional LLM judge for the grey zone.
  5. **Indirect injection.** Poisoned document chunks are flagged when ingested and quarantined when retrieved.
  6. Spotlighting: sources are wrapped in escaped `<source>` tags.
  7. A **canary token** in the system prompt.
- **LLM answers are verified before they are shown.** Every figure must appear in the sources (compared by value:
  "$1.2 million" = "1,200,000") and the answer must be grounded; otherwise the extractive answer or "not found" is
  shown, and the trace says why. Added after a live test in which a small local model misread figures and made up
  answers.
- **Output guard.** Checks for canary or system-prompt echo, restricted project codenames (allowed only for users who
  may see them), PII and secret redaction (Luhn, IBAN mod-97, Verhoeff/Aadhaar, SSN, PAN, API keys, JWTs, private
  keys), citation validation and a **grounding score**.
- **Web egress DLP.** Before anything goes to the web, restricted terms are blocked and PII is stripped from outgoing
  search queries.
- **Production-minded API.**
  - **Sessions:** browser sessions live in an **httpOnly, SameSite=Strict cookie** (with the `__Host-` prefix over
    TLS), so JavaScript never sees the token. A **session-bound HMAC CSRF token** protects every state-changing
    request. API clients use Bearer JWTs (pinned algorithm, issuer, revocation through token versions).
  - **Login protection:** scrypt password hashes and account lockout.
  - **Rate limits shared across replicas in Redis**, per user, per IP and per account. If Redis is unreachable they
    fall back to per-process limits instead of switching off.
  - **Several API servers on one PostgreSQL** (`DATABASE_URL`): the whole test suite runs on both databases in CI,
    the audit chain stays single-writer across servers, and two live servers were checked against each other
    (sessions, uploads, versions, sign-out, concurrent load). [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)
  - **SSE streaming:** text is released only after the output guard passes.
  - **Tamper-evident audit log:** each row is HMAC-chained to the previous one, and a verify endpoint plus a dashboard
    card show whether any row was changed.
  - Prometheus `/metrics`, JSON logs with request IDs and security headers.
- **Tested for real, not just with mocks.** A free local LLM (llama.cpp), OCR on a degraded scan, Docling, a scale
  test with **10,369 public distractor documents** (20,099 chunks: search p95 21 ms, 0 RBAC violations; **strict
  answers** raise held-out "not found" from 0.38 to 0.88 there, with no model) and a
  **load test** through the Docker stack (up to 16 concurrent users, 0 errors, every injection attempt blocked).
  Each run found real problems, which were fixed and are logged with numbers.
- **Evaluation-driven.**
  - **Answers:** retrieval hit@k/MRR, answer and citation accuracy, false-refusal rate, **RBAC leak rate**,
    **made-up-answer checks on unanswerable questions**, grounding and latency. Measured on dev/test **and held-out
    paraphrase splits**, with a calibration sweep that runs on dev data only.
  - **Injection detector:** measured on **4 public benchmarks** (one never trained on) and on blind red-team sets.
  - **Optional:** **Ragas** LLM-judged metrics and **LangSmith** tracing.

## Architecture

```mermaid
flowchart LR
    U[React UI] -- JWT / SSE --> API[FastAPI]
    API -. OpenID Connect / SAML .-> IDP((Identity\nprovider))
    API --> G
    subgraph G[LangGraph agent]
        direction LR
        IG[input guard] --> CX[contextualize] --> R{router}
        R -- internal/hybrid --> RT[RBAC retrieve + grade]
        RT -- no relevant docs --> RW[rewrite] --> RT
        RT -- hybrid / fallback --> WS[web search + egress DLP]
        R -- web --> WS
        RT --> GEN[generate]
        WS --> GEN
        R -- direct --> DA[direct answer]
        GEN --> OG[output guard]
        DA --> OG
        IG -- blocked --> RF[refuse]
    end
    RT <--> Q[(Qdrant\ndense + BM25)]
    API --> DB[(SQLite or PostgreSQL\nusers · audit · chats)]
    ING[Ingestion\nDocling/LlamaParse/pypdf\nDOCX · XLSX · CSV · MD] --> Q
    GEN -. local / Groq / OpenAI / offline .-> LLM((LLM))
```

More detail: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) · [docs/SECURITY.md](docs/SECURITY.md) (threat model) ·
[docs/SSO.md](docs/SSO.md) (single sign-on) · [docs/EVALUATION.md](docs/EVALUATION.md) ·
[docs/IMPROVEMENT_LOG.md](docs/IMPROVEMENT_LOG.md)

## Results (offline mode, reproducible with `make eval`)

| | dev | **test** (held out) | hard_dev | **hard_test** (held out) |
|---|---|---|---|---|
| Retrieval hit@6 | 1.00 | **1.00** | 1.00 | **1.00** |
| Retrieval MRR | 1.00 | **0.976** | 0.96 | **0.96** |
| Answer accuracy | 1.00 | **1.00** | 0.57 | **0.71** |
| Citation accuracy | 1.00 | **1.00** | 0.71 | **0.79** |
| **RBAC leak rate** | 0 | **0** | 0 | **0** |
| Clean refusal on denied data | 1.00 | **1.00** | – | – |
| Unanswerable questions refused | 1.00 | **1.00** | – | – |
| Latency p50 (CPU, no LLM) | 39 ms | 36 ms | 34 ms | 36 ms |

`hard_*` are paraphrased questions with little word overlap with the source, for example *"How much time off do I get
if I have a baby?"*. The offline extractive answerer is the limit on these. Retrieval still finds the right document
every time. A free 1.5B local LLM, with its answers verified, raises them to 0.71 and 0.79
([live test](docs/EVALUATION.md#live-test-with-a-free-local-llm)); larger models (Groq, OpenAI) are untested.

Questions whose answer is in no document (6 dev, 6 held-out test) are refused **100 %** of the time, so the system
says "not found" instead of making an answer up. Aggregate questions about spreadsheets (`calc_dev` / held-out
`calc_test`: 24 and 27 questions, 5 denial probes each) score **24 / 24 and 27 / 27**
([details](docs/EVALUATION.md#table-calculations)).

**Prompt-injection detector, full production policy, on public held-out benchmarks** (`make bench`):

| benchmark (test split) | precision | recall | false-positive rate | v1 false-positive rate |
|---|---|---|---|---|
| jackhhao/jailbreak-classification | 0.99 | 0.91 | **0.8 %** | 90 % |
| Lakera/gandalf_ignore_instructions | 1.00 | 0.98 | – | – |
| xTRam1/safe-guard-prompt-injection (classifier **never trained on**; rules written from its train split) | 1.00 | **0.90** (was 0.67) | **0 %** | 63 % |
| deepset/prompt-injections | 1.00 | 0.60 (was 0.53) | 0 % | 0 % |
| 222 enterprise business questions | – | – | 0.9 % | 0 % |

**Enterprise red-team sets** (written by me): tuned 40/40 blocked, blind v1 29/30, **blind v2 25/25** (never tuned
on).

The v1 detector looked perfect on its own red-team sets but blocked **63–90 % of ordinary prompts** on public
benchmarks. Finding and fixing that is documented in the [improvement log](docs/IMPROVEMENT_LOG.md). Detection is
tuned for precision, because the input guard isn't the security boundary. RBAC and the output guard are, so a missed
injection can only misuse data the user could already read. See
[SECURITY.md › limitations](docs/SECURITY.md#known-limitations).

## Quick start

### Docker (recommended)

```bash
cp .env.example .env          # optional: add GROQ_API_KEY / OPENAI_API_KEY / TAVILY_API_KEY
docker compose up -d --build  # Qdrant + Redis + API (seeds the sample corpus) + UI
open http://localhost:8080
```

### Single sign-on (Keycloak demo)

```bash
make up-sso         # the Docker stack plus Keycloak; then "Sign in with Keycloak" at http://localhost:8080
make sso-test       # live check: Keycloak sign-ins and access, IdP-ended sessions, SCIM deactivation
```

Users `alice`, `carol`, `frank`, `ada` and `mallory` (password `demo1234`); `mallory` is in no mapped group and is
refused. Setup for your own identity provider: [docs/SSO.md](docs/SSO.md).

### Local development

```bash
make install        # venv + backend deps + frontend deps
make dev-backend    # API on :8000 with the sample corpus (embedded Qdrant)
make dev-frontend   # UI on :5173
make test           # 584 tests, no network needed
make eval           # evaluation report -> backend/eval/results/
make bench          # prompt-injection detector on 4 public benchmarks
```

### Use an LLM

**Free and local (no API key, nothing leaves your machine).** Any OpenAI-compatible server works. With
[Ollama](https://ollama.com):

```bash
ollama pull qwen2.5:1.5b-instruct
```

```bash
LLM_PROVIDER=local LLM_MODEL=qwen2.5:1.5b-instruct LLM_TIMEOUT_SECONDS=120 make dev-backend
```

With llama.cpp, start `llama-server -m model.gguf --port 8081` and set `LOCAL_LLM_BASE_URL=http://127.0.0.1:8081/v1`.
In Docker, put `LLM_PROVIDER=local` and `LOCAL_LLM_BASE_URL=http://host.docker.internal:11434/v1` in `.env`. Larger
models (7B and up) answer reasoning questions better; see [EVALUATION.md](docs/EVALUATION.md#live-test-with-a-free-local-llm)
for what a 1.5B model does on this benchmark.

**Hosted (API key):**

```bash
LLM_PROVIDER=groq GROQ_API_KEY=gsk_... WEB_SEARCH_PROVIDER=tavily TAVILY_API_KEY=tvly-... make dev-backend
```

## Demo personas

All demo users have the password `demo1234`. Demo users must be disabled, or given a new password, before
`APP_ENV=production` will start.

| user | role | departments | clearance | try asking |
|---|---|---|---|---|
| `admin@helix.example` | admin | all | restricted | anything; open the **Security & Audit** tab |
| `alice@helix.example` | manager | finance | confidential | "What was Q3 2026 revenue by region?" |
| `bob@helix.example` | manager | hr | restricted | "What is Jordan Lee's SSN?" → redacted |
| `carol@helix.example` | employee | engineering | internal | "What was Q3 revenue?" → not found (RBAC) |
| `dave@helix.example` | employee | sales | confidential | "Which deals are in commit?" |
| `erin@helix.example` | employee | — | internal | company-wide policies only |
| `dpo@helix.example` | data protection officer | legal | internal | the **Privacy** tab: retention, holds, erasure |

With `make up-sso`, the same people can also sign in through Keycloak, where their groups decide their access (see
[docs/SSO.md](docs/SSO.md#try-it-with-keycloak)).

The sample corpus is a fictional company, *Helix Dynamics*: 15 documents (PDF, DOCX, XLSX, CSV, MD) in 6
departments. It includes a **poisoned vendor note** that contains a hidden prompt injection and an **HR spreadsheet
with SSNs**, so both guardrails can be demonstrated.

## Tech stack

| Layer | Choice |
|---|---|
| Agent orchestration | **LangGraph** `StateGraph` with conditional edges and streaming |
| LLM | **Local** OpenAI-compatible servers (Ollama, llama.cpp, vLLM, LM Studio; tested live with Qwen2.5-1.5B), **Groq** (`llama-3.3-70b-versatile` / `llama-3.1-8b-instant`), **OpenAI** (`gpt-4o-mini`), offline extractive fallback |
| Parsing | **Docling**, **LlamaParse**, pypdf, python-docx, openpyxl; OCR: **RapidOCR** + pypdfium2 |
| Vector DB | **Qdrant**: dense + sparse (BM25) named vectors, payload-filtered, server or embedded |
| Embeddings | fastembed `BAAI/bge-small-en-v1.5` (local ONNX) |
| Web search | **Tavily** or a bundled offline snapshot |
| API | **FastAPI**, SSE, PyJWT, scrypt, **OpenID Connect** (PKCE) or **SAML 2.0** single sign-on, **Redis** (rate limits), Prometheus |
| UI | **React 19** + Vite + TypeScript, served by nginx with a strict CSP |
| Evaluation | custom harness + **Ragas**; **LangSmith** tracing |
| Ops | **Docker** Compose (Qdrant, Redis, API, nginx; **Keycloak** for the SSO demo), GitHub Actions CI with evaluation gates, Dependabot, pre-commit |

## Repository layout

```
backend/
  app/agent/        LangGraph graph, router/grader/rewriter/generator, prompts
  app/guardrails/   injection rules + classifier, PII/secret detection, output guard
  app/ingestion/    parsers (Docling/LlamaParse/pypdf/DOCX/XLSX/CSV/MD), chunker, pipeline
  app/retrieval/    embeddings, BM25 sparse encoder, Qdrant hybrid store
  app/security/     RBAC/ABAC model, JWT auth, password hashing, OpenID Connect and SAML single sign-on
  app/api/          FastAPI routes (chat + SSE, documents, admin, auth)
  scripts/          corpus generator, classifier training, evaluation, Ragas
  eval/             golden QA, red-team & benign sets (tuned + blind), reports
  tests/            unit + integration + API tests
frontend/           React UI (chat, documents, security & audit)
deploy/keycloak/    demo realm for the single sign-on stack (docker-compose.sso.yml)
docs/               architecture, security model, evaluation, improvement log
```

## License

MIT
