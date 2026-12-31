# Deployment: one server or several

One API server keeps everything in a SQLite file, which is the default and needs nothing else. To run **several API
servers** (for capacity or for zero-downtime restarts), point them all at one **PostgreSQL** database with
`DATABASE_URL`, and they behave as one system.

```bash
POSTGRES_PASSWORD=… JWT_SECRET=… docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d
# BACKEND_REPLICAS=3 for three
```

## What the servers share

| State | Where | Shared by |
|---|---|---|
| users, conversations, feedback, access requests, document versions, privacy records, settings | PostgreSQL (`DATABASE_URL`) | every server |
| the hash-chained audit log | PostgreSQL; writers take a transaction advisory lock, so the chain never forks | every server |
| scheduled jobs (sync, retention, cache cleanup) | job leases in PostgreSQL: one server runs each job | every server |
| the search index | Qdrant server (`QDRANT_URL`) | every server |
| rate limits | Redis (`REDIS_URL`) | every server |
| uploaded originals (for restore, re-index, redaction) | the uploads directory (`UPLOAD_DIR`), a shared volume | every server |
| sessions | signed tokens; every server needs the same `JWT_SECRET`. Sign-out and revocation are in the database | every server |

First start is safe with several servers at once. Creating the schema, seeding the demo users and ingesting the
sample corpus each run under a lock, and an index collection that another server created a moment earlier is
simply used.

## How PostgreSQL support works

The data layer is plain SQL written in SQLite's dialect. `app/db_pg.py` gives `Database.connect()` a PostgreSQL
connection that accepts the same SQL and translates what differs:
- placeholders;
- `INSERT OR IGNORE / REPLACE` (upserts on the table's primary key);
- `json_extract`;
- case-insensitive `LIKE`;
- two-argument `MAX`/`MIN`;
- null-safe `IS` / `IS NOT`;
- `BEGIN IMMEDIATE`, which becomes an advisory lock;
- the schema types.

Rows behave like `sqlite3.Row`, and numbers come back as `int`/`float`, so audit rows read back hash exactly as
written. One set of queries means there is no second copy to keep in sync.

## How it was checked

- **The whole backend test suite runs against PostgreSQL** as well as SQLite: 605 tests (600 on SQLite, where the
  5 that need a server are skipped), every test on its own schema (`TEST_DATABASE_URL=postgresql://… pytest`). CI runs both on every push, against a `postgres:16` service.
- Concurrency tests on a real server (`tests/test_postgres.py`), each also run with its safeguard switched off to
  confirm it catches the failure:
  - two servers and six threads writing 240 audit rows at once keep one valid chain (without the lock the chain
    forks at row 2);
  - a job lease contested by 8 workers on 2 servers goes to exactly one;
  - three servers starting together seed the demo users once (without the lock, startup fails);
  - a constraint violation is an `IntegrityError` and the pooled connection recovers.
- **Two real API servers** (uvicorn, ports 8091 and 8092) on one PostgreSQL, with a Qdrant and a Redis
  container, started at the same moment:
  - the sample corpus was ingested once;
  - a token issued by one server worked on the other;
  - a conversation stored by B was read on A;
  - a document uploaded on A answered questions on B;
  - a new version uploaded on B was answered on A;
  - restoring the old version on A, from the shared stored file, changed B's answers back;
  - signing out on A revoked the token on B;
  - 60 chats from 3 users, 12 at a time, alternating servers, all succeeded and the audit chain verified on both.

  This run found one bug: both servers creating the Qdrant collection at once crashed the second. Fixed and
  covered by a test.

## Limits

- The Docker image itself was not built in the environment these checks ran in (its package mirror was
  unreachable); CI builds it on every push. The two-server check used the same code and settings outside
  containers.
- PostgreSQL is not tuned here: one pool of `DATABASE_POOL_SIZE` (default 10) connections per API process, no
  read replicas, schema migrations by `ALTER TABLE ADD COLUMN` at start (fine for added columns; a migration
  tool would be needed for anything else).
- Moving an existing SQLite deployment to PostgreSQL has no migration script yet: start PostgreSQL empty and
  re-ingest, or copy the tables.

## Settings

| Setting | Default | |
|---|---|---|
| `DATABASE_URL` | – | `postgresql://user:password@host:5432/db`; without it, SQLite at `SQLITE_PATH` |
| `DATABASE_POOL_SIZE` | `10` | connections per API process |
| `QDRANT_URL` | – | required with several servers (the embedded index is per process) |
| `REDIS_URL` | – | shared rate limits; without it each server counts on its own |
| `UPLOAD_DIR` | `DATA_DIR/uploads` | must be one shared volume |
| `JWT_SECRET` | – | the same on every server |
