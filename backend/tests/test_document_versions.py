"""Document versions and freshness: replace, compare, restore, review dates, stale and disagreeing sources."""

import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import freshness
from app.db import Database
from app.main import create_app
from app.retrieval.embeddings import HashEmbedder
from app.services import build_services
from scripts.ingest_corpus import ingest_manifest

from .conftest import PASSWORD, auth, make_settings

LEAVE_V1 = """# Leave Policy

## Paid Time Off
New employees receive 20 days of paid time off per year.
Unused days carry over up to 5 days into the next year.

## Sick Leave
Employees get 10 sick days per year.
"""
LEAVE_V2 = LEAVE_V1.replace("20 days of paid time off", "25 days of paid time off") + """
## Parental Leave
Parents get 16 weeks of paid parental leave.
"""
QUERY = "paid time off days new employees leave policy"


@pytest.fixture(scope="module")
def env(tmp_path_factory, corpus_dir):
    """An app of its own: these tests replace and delete documents."""
    svc = build_services(make_settings(tmp_path_factory.mktemp("versions")), embedder=HashEmbedder())
    ingest_manifest(svc, corpus_dir)
    with TestClient(create_app(svc.settings, services=svc)) as client:
        tokens = {}
        for name in ("admin", "alice", "bob", "carol", "erin"):
            r = client.post("/api/auth/login", json={"email": f"{name}@helix.example", "password": PASSWORD})
            tokens[name] = r.json()["access_token"]
        yield client, svc, tokens


def upload(client, token, text, name="leave_policy.md", department="company", classification="internal", **form):
    files = {"file": (name, text.encode(), "text/markdown")}
    data = {"department": department, "classification": classification, **form}
    return client.post("/api/documents", files=files, data=data, headers=auth(token))


def doc_ids_found(svc, query=QUERY):
    return {h.doc_id for h in svc.store.hybrid_search(query, ["company"], 3, limit=20, candidates=60)}


def listed(client, token, doc_id):
    return next((d for d in client.get("/api/documents", headers=auth(token)).json() if d["id"] == doc_id), None)


# ------------------------------------------------------------------ analysis
def test_what_changed_between_versions():
    changes = freshness.version_changes(LEAVE_V1, LEAVE_V2)
    assert changes["changed"] == [{"before": "New employees receive 20 days of paid time off per year.",
                                   "after": "New employees receive 25 days of paid time off per year."}]
    assert "Parents get 16 weeks of paid parental leave." in changes["added"]
    assert changes["removed"] == [] and changes["counts"] == {"changed": 1, "added": 2, "removed": 0}
    assert freshness.version_changes(LEAVE_V1, LEAVE_V1)["counts"] == {"changed": 0, "added": 0, "removed": 0}
    redacted = freshness.version_changes("Contact: none.", "Contact HR on SSN 123-45-6789 for details.")
    assert "123-45-6789" not in str(redacted)


def test_staleness():
    now = time.time()
    assert freshness.staleness({"review_by": now - 86400, "created_at": now}, 365).startswith("review was due")
    assert "over 365 days old" in freshness.staleness({"created_at": now - 400 * 86400}, 365)
    assert freshness.staleness({"effective_at": now - 400 * 86400, "created_at": now}, 365)  # the document's date
    assert freshness.staleness({"created_at": now - 400 * 86400}, 0) is None  # age check off
    assert freshness.staleness({"created_at": now, "review_by": now + 86400}, 365) is None
    assert freshness.parse_date("2027-01-31") and freshness.parse_date("") is None
    with pytest.raises(ValueError):
        freshness.parse_date("31/01/2027")


def chunk(doc_id, text, title=None):
    return SimpleNamespace(doc_id=doc_id, title=title or doc_id, text=text, source_type="internal")


def test_disagreeing_sources():
    a = chunk("handbook", "New employees receive 20 days of paid time off per year.")
    b = chunk("memo", "From January, new employees receive 25 days of paid time off per year.")
    conflicts = freshness.find_conflicts([a, b])
    assert len(conflicts) == 1 and "20 days" in conflicts[0]["a"]["sentence"] and "25" in conflicts[0]["b"]["sentence"]
    # not a disagreement: one document listing several figures, the same figure, an extra figure, another topic
    report = chunk("report", "North America revenue was $27.9 million. EMEA revenue was $14.1 million.")
    assert freshness.find_conflicts([report]) == []
    assert freshness.find_conflicts([a, chunk("x", "New employees receive 20 days of paid time off per year.")]) == []
    assert freshness.find_conflicts([a, chunk("y", "New employees receive 20 days of paid time off per year, "
                                                   "plus 2 floating holidays.")]) == []
    assert freshness.find_conflicts([a, chunk("z", "Purchase orders up to $10,000 need manager approval.")]) == []
    web = SimpleNamespace(doc_id="w", title="w", source_type="web",
                          text="New employees receive 30 days of paid time off per year.")
    assert freshness.find_conflicts([a, web]) == []


# ------------------------------------------------------------------ versions
def test_a_new_version_replaces_the_old_one_and_can_be_rolled_back(env):
    client, svc, t = env
    r = upload(client, t["admin"], LEAVE_V1, effective_date="2025-01-01")
    assert r.status_code == 201, r.text
    v1 = r.json()["doc_id"]
    assert r.json()["version"] == 1 and v1 in doc_ids_found(svc)
    assert listed(client, t["erin"], v1)["effective_date"] == "2025-01-01"

    r = upload(client, t["admin"], LEAVE_V2, replaces=v1, change_note="PTO raised to 25 days")
    assert r.status_code == 201, r.text
    body = r.json()
    v2 = body["doc_id"]
    assert body["version"] == 2 and body["replaced"] == v1
    assert body["changes"]["changed"][0]["after"].startswith("New employees receive 25 days")
    # only the current version is searchable, and listed
    found = doc_ids_found(svc)
    assert v2 in found and v1 not in found
    assert listed(client, t["erin"], v1) is None
    current = listed(client, t["erin"], v2)
    assert (current["version"], current["versions"]) == (2, 2)
    assert current["effective_date"] is None  # dates belong to a version

    history = client.get(f"/api/documents/{v1}/versions", headers=auth(t["admin"])).json()
    assert [(v["version"], v["status"]) for v in history] == [(2, "current"), (1, "superseded")]
    assert history[0]["change_note"] == "PTO raised to 25 days" and history[0]["changes"]["counts"]["changed"] == 1
    assert history[1]["can_restore"] and not history[0]["can_restore"]
    assert all(not v["can_restore"] for v in client.get(f"/api/documents/{v2}/versions",
                                                        headers=auth(t["erin"])).json())  # readers can't

    # restore version 1
    r = client.post(f"/api/documents/{v1}/restore", headers=auth(t["admin"]))
    assert r.status_code == 200, r.text
    assert r.json()["version"] == 1
    found = doc_ids_found(svc)
    assert v1 in found and v2 not in found
    assert client.post(f"/api/documents/{v1}/restore", headers=auth(t["admin"])).status_code == 409
    assert client.post(f"/api/documents/{v2}/restore", headers=auth(t["erin"])).status_code == 403
    audit = svc.db.list_audit(event_type="document_restored", limit=1)[0]
    assert audit["doc_ids"] == [v1] and audit["details"]["replaced"] == v2

    # uploading version 2 again is a restore, not a new version; the current file is a duplicate
    assert "restore that version" in upload(client, t["admin"], LEAVE_V2, replaces=v1).json()["detail"]
    assert upload(client, t["admin"], LEAVE_V1, replaces=v1).status_code == 409
    # only the current version can be replaced, within its department, by someone who manages it
    assert upload(client, t["admin"], LEAVE_V2 + "\nx", replaces=v2).status_code == 409
    assert upload(client, t["admin"], LEAVE_V2 + "\nx", replaces=v1, department="hr").status_code == 422
    assert upload(client, t["admin"], LEAVE_V2 + "\nx", replaces="nope").status_code == 404
    assert upload(client, t["alice"], LEAVE_V2 + "\nx", replaces=v1).status_code == 403

    # deleting removes every version: rows, index and files
    assert client.delete(f"/api/documents/{v1}", headers=auth(t["admin"])).status_code == 204
    assert svc.db.get_document(v1) is None and svc.db.get_document(v2) is None
    assert not list(svc.ingestion.upload_dir.glob(f"{v1}.*")) and not list(svc.ingestion.upload_dir.glob(f"{v2}.*"))
    assert not doc_ids_found(svc) & {v1, v2}


def test_history_respects_each_versions_classification(env):
    client, _, t = env
    v1 = upload(client, t["admin"], "# Travel Rules\n\nEconomy class for flights under 6 hours.\n",
                name="travel.md").json()["doc_id"]
    v2 = upload(client, t["admin"], "# Travel Rules\n\nEconomy class for flights under 8 hours.\n",
                name="travel.md", replaces=v1, classification="confidential").json()["doc_id"]
    # carol (internal clearance) can't read version 2, so she doesn't see it or what changed
    assert listed(client, t["carol"], v2) is None
    assert client.get(f"/api/documents/{v2}/versions", headers=auth(t["carol"])).status_code == 404
    mine = client.get(f"/api/documents/{v1}/versions", headers=auth(t["carol"])).json()
    assert [v["version"] for v in mine] == [1]
    full = client.get(f"/api/documents/{v1}/versions", headers=auth(t["admin"])).json()
    assert full[0]["changes"]["changed"][0]["after"] == "Economy class for flights under 8 hours."
    client.delete(f"/api/documents/{v2}", headers=auth(t["admin"]))


# ------------------------------------------------------------------ freshness
def test_answers_flag_sources_that_may_be_out_of_date(env):
    client, svc, t = env
    purchasing = next(d for d in svc.db.list_documents() if d["filename"] == "purchasing_policy.md")
    r = client.post("/api/chat", json={"question": "Who approves a purchase order above $100,000?"},
                    headers=auth(t["alice"]))
    body = r.json()
    cited = [c for c in body["citations"] if c["doc_id"] == purchasing["id"]]
    assert cited and cited[0]["stale"].startswith("review was due 2025-03-01")
    assert cited[0]["version"] == 1 and cited[0]["effective_date"] == "2024-03-01"
    stale = next(e for e in body["events"] if e["type"] == "stale_source")
    assert stale["sources"][0]["doc_id"] == purchasing["id"]

    # the finance manager sets a new review date: no longer flagged
    h = auth(t["alice"])
    assert client.patch(f"/api/documents/{purchasing['id']}", json={"review_by": "31/12/2027"}, headers=h).status_code == 422
    assert client.patch(f"/api/documents/{purchasing['id']}", json={}, headers=h).status_code == 422
    assert client.patch(f"/api/documents/{purchasing['id']}", json={"x": 1}, headers=h).status_code == 422
    assert client.patch(f"/api/documents/{purchasing['id']}", json={"review_by": "2099-01-01"},
                        headers=auth(t["bob"])).status_code == 404  # an HR manager can't read finance
    assert client.patch(f"/api/documents/{purchasing['id']}", json={"review_by": "2099-01-01"},
                        headers=auth(t["carol"])).status_code == 403  # no upload permission at all
    r = client.patch(f"/api/documents/{purchasing['id']}",
                     json={"review_by": "2099-01-01", "effective_date": "2026-12-01"}, headers=h)
    assert r.status_code == 200 and r.json()["review_by"] == "2099-01-01" and r.json()["stale"] is None
    body = client.post("/api/chat", json={"question": "Who approves a purchase order above $100,000?"},
                       headers=h).json()
    assert not any(e["type"] == "stale_source" for e in body["events"])
    assert svc.db.list_audit(event_type="document_dates", limit=1)[0]["details"]["review_by"] == "2099-01-01"


def test_answers_warn_when_documents_disagree(env):
    client, _, t = env
    a = upload(client, t["admin"], "# Parking\n\nEach employee gets 2 parking permits for the headquarters garage.\n",
               name="parking.md", effective_date="2025-02-01").json()["doc_id"]
    b = upload(client, t["admin"], "# Facilities Update\n\nEach employee now gets 3 parking permits for the "
               "headquarters garage.\n", name="facilities_update.md", effective_date="2026-11-01").json()["doc_id"]
    body = client.post("/api/chat", json={"question": "How many parking permits does each employee get for the "
                                                      "headquarters garage?"}, headers=auth(t["erin"])).json()
    cited = {c["doc_id"] for c in body["citations"]}
    assert {a, b} <= cited, body
    event = next(e for e in body["events"] if e["type"] == "sources_disagree")
    sides = {event["a"]["doc_id"]: event["a"], event["b"]["doc_id"]: event["b"]}
    assert sides[a]["date"] == "2025-02-01" and sides[b]["date"] == "2026-11-01"
    assert event[event["newer"]]["doc_id"] == b
    for doc in (a, b):
        client.delete(f"/api/documents/{doc}", headers=auth(t["admin"]))


def test_old_databases_gain_the_version_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE documents (id TEXT PRIMARY KEY, title TEXT NOT NULL, filename TEXT NOT NULL,"
                  " department TEXT NOT NULL, classification TEXT NOT NULL, sha256 TEXT NOT NULL,"
                  " size_bytes INTEGER NOT NULL, num_chunks INTEGER NOT NULL, parser TEXT NOT NULL,"
                  " uploaded_by TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(sha256, department))")
        c.execute("INSERT INTO documents VALUES ('d1','T','t.md','company','internal','x',1,1,'markdown','seed',1.0)")
    db = Database(str(path))
    [doc] = db.list_documents()
    assert (doc["id"], doc["version"], doc["status"], doc["versions"]) == ("d1", 1, "current", 1)
    assert [v["id"] for v in db.document_versions("d1")] == ["d1"]
