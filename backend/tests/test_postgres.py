"""PostgreSQL support: the SQL translation (always) and several servers on one database (with a real server).

The whole suite also runs against PostgreSQL: ``TEST_DATABASE_URL=postgresql://… pytest`` (CI does). The tests
below that need a server are skipped without it.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import uuid

import pytest

from app.db_pg import AUDIT_LOCK, Row, translate, translate_schema

KEYS = {"doc_tables": ["doc_id", "sheet"], "restricted_terms": ["term"]}


def t(sql: str, params: bool = True) -> str:
    return " ".join(translate(sql, KEYS, has_params=params).split())


def test_placeholders_and_percent_signs():
    assert t("SELECT * FROM users WHERE email=? AND id=?") == "SELECT * FROM users WHERE email=%s AND id=%s"
    # a literal % must be doubled when parameters are passed (psycopg reads it inside literals too)
    assert t("SELECT 1 FROM a WHERE x LIKE 'security.%' AND ts>=?") == \
        "SELECT 1 FROM a WHERE x ILIKE 'security.%%' AND ts>=%s"
    assert t("SELECT 1 FROM a WHERE x LIKE 'a%'", params=False) == "SELECT 1 FROM a WHERE x ILIKE 'a%'"
    assert t("SELECT '?' FROM a WHERE b=?") == "SELECT '?' FROM a WHERE b=%s"  # a ? inside a literal stays


def test_insert_or_ignore_and_replace():
    assert t("INSERT OR IGNORE INTO job_leases(name, lease_until) VALUES (?, 0)") == \
        "INSERT INTO job_leases(name, lease_until) VALUES (%s, 0) ON CONFLICT DO NOTHING"
    assert t("INSERT OR REPLACE INTO doc_tables(doc_id, sheet, position, header, rows) VALUES (?,?,?,?,?)") == (
        "INSERT INTO doc_tables(doc_id, sheet, position, header, rows) VALUES (%s,%s,%s,%s,%s) ON CONFLICT "
        "(doc_id, sheet) DO UPDATE SET position=EXCLUDED.position, header=EXCLUDED.header, rows=EXCLUDED.rows")
    with pytest.raises(ValueError, match="no primary key"):
        t("INSERT OR REPLACE INTO unknown(a) VALUES (?)")


def test_functions_and_null_safe_comparisons():
    assert t("SELECT * FROM audit_log WHERE json_extract(details,'$.outcome')=?") == \
        "SELECT * FROM audit_log WHERE (details::jsonb ->> 'outcome')=%s"
    assert t("SELECT MAX(id), MAX(a, b), MIN(x,(y+1)) FROM t") == "SELECT MAX(id), GREATEST(a, b), LEAST(x,(y+1)) FROM t"
    assert t("SELECT IFNULL(a, 0) FROM t") == "SELECT COALESCE(a, 0) FROM t"
    assert t("UPDATE u SET r=? WHERE id=? AND (role IS NOT ? OR name IS ?) AND x IS NOT NULL AND y IS NULL") == (
        "UPDATE u SET r=%s WHERE id=%s AND (role IS DISTINCT FROM %s OR name IS NOT DISTINCT FROM %s) "
        "AND x IS NOT NULL AND y IS NULL")
    assert t("BEGIN IMMEDIATE") == f"SELECT pg_advisory_xact_lock({AUDIT_LOCK})"


def test_schema_types():
    ddl = translate_schema("CREATE TABLE a (\n id INTEGER PRIMARY KEY AUTOINCREMENT, -- the id\n ts REAL NOT NULL,"
                           " n INTEGER DEFAULT 0, b BLOB);\nCREATE INDEX IF NOT EXISTS i ON a(ts);")
    assert ddl == ["CREATE TABLE a (\n id BIGSERIAL PRIMARY KEY, \n ts DOUBLE PRECISION NOT NULL, n BIGINT DEFAULT 0,"
                   " b BYTEA)", "CREATE INDEX IF NOT EXISTS i ON a(ts)"]


def test_rows_behave_like_sqlite_rows():
    row = Row([1, "a"], ("id", "name"))
    assert row[0] == 1 and row["name"] == "a" and dict(row) == {"id": 1, "name": "a"} and tuple(row) == (1, "a")
    with pytest.raises(IndexError):
        row["missing"]


# ------------------------------------------------------------------ with a server
URL = os.environ.get("TEST_DATABASE_URL")
needs_server = pytest.mark.skipif(not URL, reason="set TEST_DATABASE_URL=postgresql://… to run")


@pytest.fixture
def schema_url():
    import psycopg

    schema = f"t_{uuid.uuid4().hex[:16]}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"CREATE SCHEMA {schema}")
    sep = "&" if "?" in URL else "?"
    yield f"{URL}{sep}options=-csearch_path%3D{schema}"
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute(f"DROP SCHEMA {schema} CASCADE")


@needs_server
def test_two_servers_writing_the_audit_log_at_once_keep_one_chain(schema_url):
    from app.db import Database

    key = b"k" * 32
    servers = [Database(schema_url, audit_key=key, pool_size=4) for _ in range(2)]
    errors: list[Exception] = []

    def write(db, worker):
        try:
            for i in range(40):
                db.audit(request_id=f"{worker}-{i}", user_id="u", user_email="u@x", event_type="chat",
                         query=f"q{i}", latency_ms=1.5, details={"n": i, "ok": True})
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(servers[w % 2], w)) for w in range(6)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors
    result = servers[0].verify_audit_chain()
    assert result["valid"] and result["checked"] == 240, result
    assert servers[1].verify_audit_chain()["valid"]


@needs_server
def test_a_job_lease_is_held_by_one_server_only(schema_url):
    from app.db import Database

    a, b = Database(schema_url), Database(schema_url)
    won = []
    barrier = threading.Barrier(8)

    def take(db):
        barrier.wait()
        won.append(db.try_lease("retention", 60))

    threads = [threading.Thread(target=take, args=(db,)) for db in [a, b] * 4]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert won.count(True) == 1
    a.release_lease("retention")
    assert b.try_lease("retention", 60)


@needs_server
def test_constraint_violation_is_an_integrity_error_and_the_pool_recovers(schema_url):
    from app.db import Database

    db = Database(schema_url, pool_size=1)
    db.create_user("a@x.example", "A", "h", "employee", ["sales"], "internal")
    with pytest.raises(sqlite3.IntegrityError):
        db.create_user("a@x.example", "A again", "h", "employee", ["sales"], "internal")
    assert db.get_user_by_email("a@x.example")["name"] == "A"  # the one connection was rolled back and reused
    assert db.backend == "postgresql"


@needs_server
def test_numbers_round_trip_without_decimals(schema_url):
    from app.db import Database

    db = Database(schema_url)
    with db.connect() as c:
        row = c.execute("SELECT COALESCE(SUM(blocked), 0) AS s, AVG(latency_ms) AS a, COUNT(*) AS n"
                        " FROM audit_log").fetchone()
    assert type(row["s"]) is int and row["a"] is None and type(row["n"]) is int


@needs_server
def test_servers_starting_together_seed_the_demo_users_once(schema_url, tmp_path):
    from app.config import Settings
    from app.retrieval.embeddings import HashEmbedder
    from app.services import build_services

    built, errors = [], []
    barrier = threading.Barrier(3)

    def start(i):
        try:
            barrier.wait()
            settings = Settings(app_env="test", data_dir=tmp_path / str(i), database_url=schema_url,
                                embedding_provider="hash", sync_scheduler=False, retention_scheduler=False,
                                translation=False, log_level="WARNING")
            built.append(build_services(settings, embedder=HashEmbedder()))
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=start, args=(i,)) for i in range(3)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert not errors and len(built) == 3
    emails = [u["email"] for u in built[0].db.list_users()]
    assert len(emails) == len(set(emails)) >= 7


def test_a_collection_created_by_another_server_meanwhile_is_used():
    """Two servers start together: both see no collection, one creates it, the other's create fails."""
    from app.retrieval.embeddings import HashEmbedder
    from app.retrieval.vectorstore import QdrantStore

    store = QdrantStore(HashEmbedder(), "race", path=None)
    client, real_create = store.client, store.client.create_collection
    seen = {"exists": 0}
    real_exists = client.collection_exists

    def exists_late(name):  # the first check runs before the other server's create lands
        seen["exists"] += 1
        return False if seen["exists"] == 1 else real_exists(name)

    def create_then_conflict(name, **kw):
        real_create(name, **kw)  # the other server wins ...
        raise RuntimeError("Collection `race` already exists!")  # ... and our create is refused

    client.collection_exists, client.create_collection = exists_late, create_then_conflict
    store._ensure_collection()  # no error: the existing collection is checked and used
    client.create_collection = real_create
    assert real_exists("race")
