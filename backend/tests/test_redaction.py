"""Removing a person's name from inside documents and conversations; retention by classification and type."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from app import privacy, redaction
from app.main import create_app
from app.retrieval.embeddings import HashEmbedder
from app.services import build_services

from .conftest import PASSWORD, auth, make_settings

DAY = 86400
REVIEW_V1 = """# Vendor Review 2026

## Approvals
The Northwind renewal was approved by Dave Sales on 3 March.
Escalations go to dave@helix.example or to Sales, Dave in his absence.
"""
REVIEW_V2 = REVIEW_V1 + "\n## Update\nDave Sales's team now owns the renewal.\n"
PIPELINE = ("Deal,Owner,Amount\nNorthwind,Dave Sales,120000\nContoso,Sam Ortiz,90000\n"
            "Fabrikam,Dave Sales,50000\n")


@pytest.fixture
def api(tmp_path):
    svc = build_services(make_settings(tmp_path), embedder=HashEmbedder())
    with TestClient(create_app(svc.settings, services=svc)) as client:
        tokens = {n: client.post("/api/auth/login", json={"email": f"{n}@helix.example", "password": PASSWORD})
                  .json()["access_token"] for n in ("admin", "dpo", "carol", "dave")}
        yield client, svc, tokens


def ingest(svc, name, text, dept="sales", **kw):
    return svc.ingestion.ingest(name, text.encode(), department=dept, classification="internal",
                                uploaded_by="admin@helix.example", **kw)


def stored_text(svc, doc_id):
    return "\n".join(f.read_text(errors="ignore") for f in svc.ingestion.upload_dir.glob(f"{doc_id}.*"))


def test_terms_match_whole_names_in_any_form():
    p = redaction.compile_terms(["Dave Sales", "dave@helix.example"])
    text = ("Approved by Dave  Sales. Ask Sales, Dave or DAVE SALES's team; mail dave@helix.example. "
            "Not davesales, not Dave Salesforce, not bob.dave@helix.example.org.")
    out = p.sub("[redacted]", text)
    assert out.count("[redacted]") == 4, out
    assert "davesales" in out and "Dave Salesforce" in out and "bob.dave@helix.example.org" in out
    for bad in (["ab"], ["123"], [], [" "], ["a", "b", "c", "d", "e", "f"]):
        with pytest.raises(privacy.PrivacyError):
            redaction.compile_terms(bad)


def test_the_privacy_officer_finds_and_redacts_a_person_everywhere(api):
    client, svc, t = api
    h = auth(t["dpo"])
    dave = svc.db.get_user_by_email("dave@helix.example")["id"]
    v1 = ingest(svc, "vendor_review.md", REVIEW_V1)
    v2 = ingest(svc, "vendor_review.md", REVIEW_V2, replaces=v1.doc_id)
    sheet = ingest(svc, "pipeline.csv", PIPELINE)
    unrelated = ingest(svc, "travel.md", "# Travel\n\nEconomy class for flights under six hours.\n")
    # someone else asked about him; the answer quotes the review
    asked = client.post("/api/chat", json={"question": "Who approved the Northwind renewal, Dave Sales?",
                                           "allow_web": False}, headers=auth(t["dave"]))
    assert asked.status_code == 200

    found = client.post("/api/admin/privacy/mentions", json={"user_id": dave}, headers=h)
    assert found.status_code == 200, found.text
    docs = {d["id"]: d for d in found.json()["documents"]}
    assert set(docs) == {v2.doc_id, sheet.doc_id}  # the current id stands for the whole series
    assert docs[v2.doc_id]["versions"] == 2 and docs[v2.doc_id]["mentions"] >= 6
    assert "text" not in json.dumps(found.json()).lower().replace("context", "")  # titles and counts only
    assert found.json()["conversations"]["messages"] >= 1
    # only the privacy role: an employee can't search for people
    assert client.post("/api/admin/privacy/mentions", json={"terms": ["Dave Sales"]},
                       headers=auth(t["carol"])).status_code == 403

    done = client.post("/api/admin/privacy/mentions/redact",
                       json={"user_id": dave, "doc_ids": [v2.doc_id, sheet.doc_id, unrelated.doc_id],
                             "reference": "DSR-1042"}, headers=h)
    assert done.status_code == 200, done.text
    counts = done.json()["counts"]
    assert counts["documents"] == 2 and counts["versions"] == 3 and counts["messages"] >= 1
    assert done.json()["details"]["skipped"] == [{"id": unrelated.doc_id,
                                                  "why": "no mention found (or not a current document)"}]

    pattern = redaction.compile_terms(["Dave Sales", "dave@helix.example"])
    current = svc.store.document_text(v2.doc_id)
    assert "[redacted]" in current and not pattern.search(current)
    hits = svc.store.hybrid_search("Northwind renewal approved", ["sales"], 3, limit=5)
    assert hits and all(not pattern.search(h.text) for h in hits)
    for doc in (v1.doc_id, v2.doc_id, sheet.doc_id):  # stored originals keep only the redacted text
        assert not pattern.search(stored_text(svc, doc)) and "[redacted]" in stored_text(svc, doc)
    tables = svc.db.get_tables([sheet.doc_id])
    assert "Dave Sales" not in json.dumps(tables) and "Sam Ortiz" in json.dumps(tables)
    with svc.db.connect() as c:
        assert not any(pattern.search(r[0] + r[1]) for r in c.execute("SELECT content, metadata FROM messages"))
        assert not any(pattern.search(r[0]) for r in c.execute("SELECT title FROM conversations"))
    # restoring the old version brings back the redacted text, not the name
    restored = client.post(f"/api/documents/{v1.doc_id}/restore", headers=auth(t["admin"]))
    assert restored.status_code == 200, restored.text
    text = svc.store.document_text(v1.doc_id)
    assert "[redacted]" in text and not pattern.search(text)
    # the audit log records the run, never the name
    event = svc.db.list_audit(event_type="mentions_redacted")[0]
    assert event["details"]["reference"] == "DSR-1042" and not pattern.search(json.dumps(event))
    assert client.post("/api/admin/privacy/mentions", json={"user_id": dave}, headers=h).json()["documents"] == []


def test_held_and_synced_documents_are_not_redacted(api):
    client, svc, t = api
    h = auth(t["dpo"])
    held = ingest(svc, "investigation.md", "# Investigation\n\nInterview notes with Dave Sales.\n", dept="legal")
    privacy.place_document_hold(svc.db, department=None, doc_id=held.doc_id, reason="Litigation hold",
                                actor="dpo@helix.example")
    found = client.post("/api/admin/privacy/mentions", json={"terms": ["Dave Sales"]}, headers=h).json()
    row = next(d for d in found["documents"] if d["id"] == held.doc_id)
    assert "hold" in row["blocked"]
    done = client.post("/api/admin/privacy/mentions/redact", json={"terms": ["Dave Sales"], "doc_ids": [held.doc_id],
                                                                   "conversations": False}, headers=h).json()
    assert done["counts"]["documents"] == 0 and "hold" in done["details"]["skipped"][0]["why"]
    assert "Dave Sales" in svc.store.document_text(held.doc_id)
    # a person under legal hold: their mentions are evidence too
    dave = svc.db.get_user_by_email("dave@helix.example")["id"]
    privacy.place_hold(svc.db, dave, "Pending lawsuit", "dpo@helix.example")
    r = client.post("/api/admin/privacy/mentions/redact", json={"user_id": dave, "doc_ids": []}, headers=h)
    assert r.status_code == 409


# ------------------------------------------------------------------ retention by classification and type
def test_name_forms_and_roles_next_to_a_name():
    forms = dict(redaction._name_forms("David Sales"))
    assert forms["Dave"] == "nickname" and forms["Dave Sales"] == "nickname" and forms["D. Sales"] == "initial"
    assert forms["David"] == "first name"
    assert dict(redaction._name_forms("Bob Lane"))["Robert Lane"] == "nickname"  # both ways
    assert redaction._name_forms("dave@helix.example") == [] and redaction._name_forms("Dave") == []
    text = ("Approved by Dave Sales, VP of Sales, on 3 March. Chief Financial Officer Priya Shah signed. "
            "Dave Sales (Head of Partnerships) joined. Dave Sales, Sam Ortiz and Lee attended.")
    roles = {m["role"] for n in ("Dave Sales", "Priya Shah") for p in redaction._role_patterns(n)
             for m in p.finditer(text)}
    assert roles == {"VP of Sales", "Chief Financial Officer", "Head of Partnerships"}  # not "Sam Ortiz"


NOTES = """# Northwind account notes

Dave Sales, VP of Sales, owns the Northwind renewal. Ask the VP of Sales before any discount.
Dave will send the contract on Friday.
"""
OTHER = """# Sales org chart 2024

The VP of Sales in 2024 was Morgan Reyes. Dave from IT fixed the laptops.
"""


def test_nicknames_and_roles_are_redacted_only_where_the_person_is_named(api):
    client, svc, t = api
    h = auth(t["dpo"])
    dave = svc.db.get_user_by_email("dave@helix.example")["id"]
    notes = ingest(svc, "northwind_notes.md", NOTES)
    other = ingest(svc, "org_chart.md", OTHER)

    got = client.post("/api/admin/privacy/mentions/suggest", json={"user_id": dave}, headers=h)
    assert got.status_code == 200, got.text
    aliases = {a["term"]: a for a in got.json()["aliases"]}
    assert aliases["VP of Sales"]["kind"] == "role" and aliases["VP of Sales"]["documents"] == 1
    assert aliases["VP of Sales"]["documents_anywhere"] == 2  # the org chart's is someone else
    assert aliases["Dave"]["documents"] == 1 and aliases["Dave"]["documents_anywhere"] == 2
    assert "Morgan" not in got.text and "laptops" not in got.text  # terms and counts, never the text
    assert client.post("/api/admin/privacy/mentions/suggest", json={"user_id": dave},
                       headers=auth(t["carol"])).status_code == 403

    nearby = ["VP of Sales", "Dave"]
    found = client.post("/api/admin/privacy/mentions", json={"user_id": dave, "nearby": nearby}, headers=h).json()
    docs = {d["id"]: d for d in found["documents"]}
    assert set(docs) == {notes.doc_id} and docs[notes.doc_id]["mentions"] == 4  # name, role twice, "Dave"
    done = client.post("/api/admin/privacy/mentions/redact",
                       json={"user_id": dave, "nearby": nearby, "doc_ids": [notes.doc_id, other.doc_id]}, headers=h)
    assert done.status_code == 200, done.text
    assert done.json()["counts"]["mentions"] == 4 and done.json()["details"]["nearby"] == 2
    text = svc.store.document_text(notes.doc_id)
    assert "VP of Sales" not in text and "Dave" not in text and text.count("[redacted]") == 4
    kept = svc.store.document_text(other.doc_id)  # someone else's role, another Dave: untouched
    assert "The VP of Sales in 2024 was Morgan Reyes" in kept and "Dave from IT" in kept
    # the audit log keeps counts, never the terms
    with svc.db.connect() as c:
        row = c.execute("SELECT details FROM audit_log WHERE event_type='mentions_redacted'").fetchone()
    assert "VP of Sales" not in row["details"] and "Dave" not in row["details"]


def test_conversations_get_nearby_terms_only_if_they_name_the_person(api):
    _, svc, _ = api
    with svc.db.connect() as c:
        for cid, title, content in (("c1", "Dave Sales approvals", "Does the VP of Sales approve this?"),
                                    ("c2", "Discounts", "Does the VP of Sales approve this?")):
            c.execute("INSERT INTO conversations (id, user_id, title, created_at, updated_at) VALUES (?,?,?,?,?)",
                      (cid, "u-x", title, time.time(), time.time()))
            c.execute("INSERT INTO messages (id, conversation_id, role, content, metadata, created_at) "
                      "VALUES (?,?,?,?,?,?)", (f"m-{cid}", cid, "user", content, "{}", time.time()))
    terms = redaction.Terms(["Dave Sales"], ["VP of Sales"])
    assert redaction.Redactor(svc).find(terms)["conversations"]["messages"] == 1
    redaction.Redactor(svc)._redact_conversations(terms)
    with svc.db.connect() as c:
        msgs = {r["conversation_id"]: r["content"] for r in c.execute("SELECT conversation_id, content FROM messages")}
    assert msgs == {"c1": "Does the [redacted] approve this?", "c2": "Does the VP of Sales approve this?"}


def test_retention_rule_order_and_type_guess():
    policy = {"document_days": 3650, "department_document_days": {"hr": 730},
              "classification_document_days": {"restricted": 365, "public": 0},
              "type_document_days": {"contract": 2555}}
    assert privacy.document_rule(policy, "finance", "internal", "report") == (3650, "default")
    assert privacy.document_rule(policy, "hr", "internal", "report") == (730, "department hr")
    assert privacy.document_rule(policy, "hr", "restricted", "report") == (365, "classification restricted")
    assert privacy.document_rule(policy, "hr", "restricted", "contract") == (2555, "type contract")
    assert privacy.document_rule(policy, "hr", "public", None) == (0, "classification public")  # 0 keeps
    assert privacy.guess_document_type("Master Services Agreement - Contoso") == "contract"
    assert privacy.guess_document_type("Purchasing and Approval Policy") == "policy"
    assert privacy.guess_document_type("Q3 2026 Financial Report") == "financial"
    assert privacy.guess_document_type("Incident Response Runbook") == "guide"
    assert privacy.guess_document_type("Board Resolution 2026 07 Scan") == "minutes"
    assert privacy.guess_document_type("Lunch menu") == "other"
    with pytest.raises(privacy.PrivacyError):
        privacy.validate_policy({"chat_days": 1, "access_request_days": 0, "audit_days": 0,
                                 "type_document_days": {"poem": 3}})
    with pytest.raises(privacy.PrivacyError):
        privacy.validate_policy({"chat_days": 1, "access_request_days": 0, "audit_days": 0,
                                 "classification_document_days": {"secret": 3}})


def test_retention_by_type_and_classification(api):
    client, svc, t = api
    h = auth(t["admin"])

    def upload(name, classification, days_old, doc_type=None):
        files = {"file": (f"{name}.md", f"# {name}\n\nThe {name} text.\n".encode(), "text/markdown")}
        data = {"department": "legal", "classification": classification, **({"doc_type": doc_type} if doc_type else {})}
        r = client.post("/api/documents", files=files, data=data, headers=h)
        assert r.status_code == 201, r.text
        with svc.db.connect() as c:
            c.execute("UPDATE documents SET created_at=? WHERE id=?", (time.time() - days_old * DAY, r.json()["doc_id"]))
        return r.json()["doc_id"]

    contract = upload("Northwind Supply Agreement", "confidential", 1500)  # guessed: contract, 7 years
    memo = upload("Litigation Memo", "restricted", 400, doc_type="report")  # restricted: 1 year
    notes = upload("Meeting Notes", "internal", 400)                         # legal default: 3 years
    assert client.post("/api/documents", files={"file": ("x.md", b"# x\n\ny", "text/markdown")},
                       data={"department": "legal", "classification": "internal", "doc_type": "poem"},
                       headers=h).status_code == 422
    policy = client.get("/api/admin/privacy/policy", headers=h).json()
    policy = {k: v for k, v in policy.items() if k not in ("updated_by", "updated_at")}
    policy |= {"department_document_days": {"legal": 1095}, "classification_document_days": {"restricted": 365},
               "type_document_days": {"contract": 2555}}
    assert client.put("/api/admin/privacy/policy", json=policy, headers=h).status_code == 200, policy
    record = {d["id"]: d for d in client.get("/api/admin/privacy/documents", headers=h).json()}
    assert record[contract]["doc_type"] == "contract" and record[contract]["rule"] == "type contract"
    assert record[memo]["keep_days"] == 365 and record[notes]["rule"] == "department legal"

    preview = client.post("/api/admin/privacy/retention/run", json={"dry_run": True}, headers=h).json()
    why = {d["title"]: d["why"] for d in preview["details"]["documents"]}
    assert why == {"Litigation Memo": "not updated for 365 days (classification restricted rule)"}
    # retyping the memo as a contract keeps it (the type rule wins)
    assert client.patch(f"/api/documents/{memo}", json={"doc_type": "contract"}, headers=h).status_code == 200
    preview = client.post("/api/admin/privacy/retention/run", json={"dry_run": True}, headers=h).json()
    assert preview["details"]["documents"] == []
    assert client.patch(f"/api/documents/{memo}", json={"doc_type": "poem"}, headers=h).status_code == 422
