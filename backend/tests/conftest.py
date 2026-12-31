from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.retrieval.embeddings import HashEmbedder  # noqa: E402
from app.security.auth import principal_from_user  # noqa: E402
from app.services import build_services  # noqa: E402
from scripts.generate_sample_corpus import generate  # noqa: E402
from scripts.ingest_corpus import ingest_manifest  # noqa: E402

PASSWORD = "demo1234"


# TEST_DATABASE_URL=postgresql://… runs every test against PostgreSQL: each test database is a fresh schema
# (the same file path maps to the same schema, so "restart the server" tests still find their data).
_PG_SCHEMAS: dict[str, str] = {}


def _pg_url(sqlite_path) -> str:
    import uuid

    import psycopg

    url = os.environ["TEST_DATABASE_URL"]
    key = str(sqlite_path)
    if key == ":memory:" or key not in _PG_SCHEMAS:
        schema = f"t_{uuid.uuid4().hex[:16]}"
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f"CREATE SCHEMA {schema}")
        if key != ":memory:":
            _PG_SCHEMAS[key] = schema
    else:
        schema = _PG_SCHEMAS[key]
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}options=-csearch_path%3D{schema}"


def make_settings(tmp: Path, **overrides) -> Settings:
    base = dict(app_env="test", data_dir=tmp, sqlite_path=":memory:", embedding_provider="hash",
                rate_limit_per_minute=1000, log_level="WARNING", sync_scheduler=False, retention_scheduler=False,
                answer_cache=False, translation=False)
    base.update(overrides)
    if os.environ.get("TEST_DATABASE_URL") and "database_url" not in overrides:
        base["database_url"] = _pg_url(base["sqlite_path"])
    return Settings(**base)


@pytest.fixture(scope="session")
def corpus_dir(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("corpus")
    generate(out)
    return out


@pytest.fixture(scope="session")
def services(tmp_path_factory, corpus_dir):
    tmp = tmp_path_factory.mktemp("runtime")
    svc = build_services(make_settings(tmp), embedder=HashEmbedder())
    ingest_manifest(svc, corpus_dir)
    return svc


@pytest.fixture(scope="session")
def principals(services) -> dict:
    return {u["email"].split("@")[0]: principal_from_user(u) for u in services.db.list_users()}


@pytest.fixture(scope="session")
def client(services):
    app = create_app(services.settings, services=services)
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="session")
def tokens(client) -> dict:
    out = {}
    for name in ("admin", "alice", "bob", "carol", "dave", "erin"):
        r = client.post("/api/auth/login", json={"email": f"{name}@helix.example", "password": PASSWORD})
        assert r.status_code == 200, r.text
        out[name] = r.json()["access_token"]
    return out


@pytest.fixture
def make_app_client(tmp_path):
    """Fresh app + services (no corpus) with setting overrides, for tests that change global state."""
    clients = []

    def _make(**overrides):
        svc = build_services(make_settings(tmp_path, **overrides), embedder=HashEmbedder())
        c = TestClient(create_app(svc.settings, services=svc))
        c.__enter__()
        clients.append(c)
        return c, svc

    yield _make
    for c in clients:
        c.__exit__(None, None, None)


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}
