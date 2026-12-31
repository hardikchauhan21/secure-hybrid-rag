"""Feedback review: the 👎 reason, the admin queue, diagnosis, the regression-set export."""

import json
import sqlite3

import pytest

from app.api.schemas import FeedbackReason, RootCause
from app.db import Database
from app.feedback import REASONS, ROOT_CAUSES

from .conftest import PASSWORD, auth

PTO = "How many PTO days do new employees receive?"
REVENUE = "What was total revenue in Q3 2026?"


@pytest.fixture(scope="module")
def tokens(client):
    """Fresh sign-ins: other modules revoke the shared session tokens (logout, password change)."""
    out = {}
    for name in ("admin", "alice", "bob", "carol", "dave", "erin"):
        r = client.post("/api/auth/login", json={"email": f"{name}@helix.example", "password": PASSWORD})
        assert r.status_code == 200, r.text
        out[name] = r.json()["access_token"]
    return out


def ask(client, token, question):
    r = client.post("/api/chat", json={"question": question}, headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def rate(client, token, message_id, rating=-1, **extra):
    r = client.post("/api/feedback", json={"message_id": message_id, "rating": rating, **extra},
                    headers=auth(token))
    assert r.status_code == 204, r.text


def queue(client, token, **params):
    r = client.get("/api/admin/feedback", params=params, headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def item_for(client, admin, message_id, **params):
    items = queue(client, admin, status="all", rating="all", limit=200, **params)["items"]
    return next((i for i in items if i["message_id"] == message_id), None)


def review(client, admin, fid, **body):
    return client.patch(f"/api/admin/feedback/{fid}", json=body, headers=auth(admin))


def test_reason_and_review_lists_stay_in_sync_with_the_api():
    assert set(REASONS) == set(FeedbackReason.__args__)
    assert set(ROOT_CAUSES) == set(RootCause.__args__)


def test_an_unhelpful_answer_reaches_the_queue_with_its_context(client, tokens):
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="outdated",
         comment="We moved to 25 days. Write to me at erin.private@gmail.com, SSN 123-45-6789")
    item = item_for(client, tokens["admin"], answer["message_id"])
    assert item["status"] == "open" and item["rating"] == -1 and item["reason"] == "outdated"
    assert item["question"] == PTO and item["answer"] == answer["answer"]
    assert item["user"]["email"] == "erin@helix.example"
    assert item["route"] and item["citations"] and item["citations"][0]["filename"]
    # what the user typed is redacted for the reviewer, as in the audit log
    assert "123-45-6789" not in item["comment"] and "erin.private@gmail.com" not in item["comment"]
    assert "25 days" in item["comment"]
    # the open 👎 queue is the default view
    assert any(i["message_id"] == answer["message_id"] for i in queue(client, tokens["admin"])["items"])


def test_only_reviewers_see_other_peoples_questions(client, tokens):
    answer = ask(client, tokens["dave"], PTO)
    rate(client, tokens["dave"], answer["message_id"], reason="wrong")
    fid = item_for(client, tokens["admin"], answer["message_id"])["id"]
    for user in ("alice", "bob", "carol"):  # managers included
        h = auth(tokens[user])
        assert client.get("/api/admin/feedback", headers=h).status_code == 403
        assert client.get("/api/admin/feedback/summary", headers=h).status_code == 403
        assert client.get("/api/admin/feedback/export", headers=h).status_code == 403
        assert client.patch(f"/api/admin/feedback/{fid}", json={"status": "resolved"}, headers=h).status_code == 403
        assert client.post(f"/api/admin/feedback/{fid}/diagnose", headers=h).status_code == 403


def test_a_review_is_recorded_audited_and_reopened_when_the_user_says_more(client, tokens, services):
    admin = tokens["admin"]
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="incomplete")
    fid = item_for(client, admin, answer["message_id"])["id"]

    r = review(client, admin, fid, status="resolved", root_cause="outdated_document", review_note="handbook v3")
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["status"], body["root_cause"], body["review_note"]) == ("resolved", "outdated_document",
                                                                          "handbook v3")
    assert body["reviewed_by"] == "admin@helix.example" and body["reviewed_at"]
    audit = services.db.list_audit(event_type="feedback_reviewed", limit=5)
    assert audit[0]["details"]["feedback_id"] == fid and audit[0]["details"]["status"] == "resolved"
    assert answer["message_id"] not in {i["message_id"] for i in queue(client, admin)["items"]}  # left the queue

    rate(client, tokens["erin"], answer["message_id"], reason="incomplete")  # same rating again: still resolved
    assert item_for(client, admin, answer["message_id"])["status"] == "resolved"
    rate(client, tokens["erin"], answer["message_id"], reason="incomplete", comment="still missing part-timers")
    reopened = item_for(client, admin, answer["message_id"])
    assert reopened["status"] == "open" and reopened["review_note"] == "handbook v3"  # the note is kept

    assert review(client, admin, fid, root_cause=None).json()["root_cause"] is None  # null clears a field
    assert review(client, admin, fid, status="bogus").status_code == 422
    assert review(client, admin, fid, unknown=1).status_code == 422
    assert review(client, admin, fid).status_code == 422  # nothing to change
    assert review(client, admin, "nope", status="resolved").status_code == 404


def test_feedback_validation(client, tokens):
    answer = ask(client, tokens["erin"], PTO)
    h = auth(tokens["erin"])
    post = lambda **b: client.post("/api/feedback", json={"message_id": answer["message_id"], **b}, headers=h)  # noqa: E731
    assert post(rating=1, reason="wrong").status_code == 422  # a reason is for 👎 only
    assert post(rating=-1, reason="because").status_code == 422
    assert post(rating=-1, comment="x" * 2001).status_code == 422
    assert post(rating=-1, reason="other", comment="fine").status_code == 204


def test_ratings_come_back_with_the_conversation(client, tokens):
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="sources", comment="cite the policy")
    conv = client.get(f"/api/conversations/{answer['conversation_id']}", headers=auth(tokens["erin"])).json()
    rated = [m for m in conv["messages"] if m.get("feedback")]
    assert [m["id"] for m in rated] == [answer["message_id"]]
    assert rated[0]["feedback"] == {"rating": -1, "reason": "sources", "comment": "cite the policy"}


def test_deleting_a_conversation_removes_its_feedback(client, tokens):
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="wrong")
    fid = item_for(client, tokens["admin"], answer["message_id"])["id"]
    assert client.delete(f"/api/conversations/{answer['conversation_id']}",
                         headers=auth(tokens["erin"])).status_code == 204
    assert item_for(client, tokens["admin"], answer["message_id"]) is None
    assert review(client, tokens["admin"], fid, status="resolved").status_code == 404


def diagnose(client, token, fid):
    r = client.post(f"/api/admin/feedback/{fid}/diagnose", headers=auth(token))
    assert r.status_code == 200, r.text
    return r.json()


def test_diagnosis_tells_access_from_a_search_miss(client, tokens, services):
    admin = tokens["admin"]
    # carol (engineering) can't read the finance report: "not found" is right
    denied = ask(client, tokens["carol"], REVENUE)
    rate(client, tokens["carol"], denied["message_id"], reason="not_found")
    result = diagnose(client, admin, item_for(client, admin, denied["message_id"])["id"])
    assert result["verdict"] == "access" and result["suggested_root_cause"] == "access"
    assert result["hidden_matches"] > 0 and "finance/confidential" in result["explanation"]
    hidden = [m for m in result["all_matches"] if not m["readable_by_asker"]]
    assert {m["department"] for m in hidden} == {"finance"}
    assert result["asker"]["email"] == "carol@helix.example"
    audit = services.db.list_audit(event_type="feedback_diagnosed", limit=1)[0]
    assert audit["details"]["verdict"] == "access"

    # erin's PTO answer cited the handbook, which matches: the search worked
    found = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], found["message_id"], reason="wrong")
    result = diagnose(client, admin, item_for(client, admin, found["message_id"])["id"])
    assert result["verdict"] == "answer_step"
    assert any(m["filename"] == "employee_handbook.md" for m in result["asker_matches"])
    # documents she can't read may match too (the HR benefits guide); they are counted, never in her matches
    assert result["hidden_matches"] == sum(not m["readable_by_asker"] for m in result["all_matches"])
    assert all(m["department"] in ("company",) for m in result["asker_matches"])

    gap = ask(client, tokens["erin"], "What is the airspeed velocity of an unladen swallow in our cafeteria?")
    rate(client, tokens["erin"], gap["message_id"], reason="not_found")
    result = diagnose(client, admin, item_for(client, admin, gap["message_id"])["id"])
    assert result["verdict"] == "content_gap", result


def test_reviewed_items_become_regression_cases(client, tokens):
    admin = tokens["admin"]
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="incomplete")
    fid = item_for(client, admin, answer["message_id"])["id"]

    r = review(client, admin, fid, add_to_eval=True)  # nothing says what a correct answer is yet
    assert r.status_code == 422 and "correct answer" in r.json()["detail"]
    assert item_for(client, admin, answer["message_id"])["add_to_eval"] is False
    bad = review(client, admin, fid, expected={"expect": "answer", "keywords": ["20 days"]})  # no source
    assert bad.status_code == 422
    assert review(client, admin, fid, expected={"expect": "maybe"}).status_code == 422

    ok = review(client, admin, fid, status="resolved", add_to_eval=True,
                expected={"expect": "answer", "keywords": [" 20 days ", ""], "source": "employee_handbook.md"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["expected"] == {"expect": "answer", "keywords": ["20 days"], "source": "employee_handbook.md"}

    made_up = ask(client, tokens["carol"], REVENUE)
    rate(client, tokens["carol"], made_up["message_id"], reason="wrong")
    fid2 = item_for(client, admin, made_up["message_id"])["id"]
    assert review(client, admin, fid2, add_to_eval=True,
                  expected={"expect": "not_found", "keywords": ["48.2"]}).status_code == 200

    r = client.get("/api/admin/feedback/export", headers=auth(admin))
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    assert "attachment" in r.headers["content-disposition"]
    cases = {c["id"]: c for c in map(json.loads, r.text.splitlines())}
    case = cases[f"fb-{fid[:8]}"]
    assert case == {"id": f"fb-{fid[:8]}", "split": "feedback", "user": "erin", "question": PTO,
                    "expect": "answer", "keywords": ["20 days"], "source": "employee_handbook.md", "forbidden": []}
    deny = cases[f"fb-{fid2[:8]}"]
    assert deny["expect"] == "deny" and deny["kind"] == "unanswerable" and deny["forbidden"] == ["48.2"]
    assert deny["user"] == "carol"


def test_summary_counts_reasons_answer_types_and_documents(client, tokens):
    answer = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], answer["message_id"], reason="outdated")
    good = ask(client, tokens["erin"], PTO)
    rate(client, tokens["erin"], good["message_id"], rating=1)
    r = client.get("/api/admin/feedback/summary", headers=auth(tokens["admin"]))
    assert r.status_code == 200
    s = r.json()
    assert s["up"] >= 1 and s["down"] >= 1 and s["ratings"] == s["up"] + s["down"]
    assert 0 < s["satisfaction"] < 1
    assert s["reasons"]["outdated"] >= 1
    assert any(d["title"] for d in s["documents"])  # the cited handbook is counted
    assert s["per_day"] and s["per_day"][-1]["down"] >= 1
    assert s["counts"]["down"].get("open", 0) >= 1


def test_feedback_from_a_follow_up_keeps_the_question_the_agent_searched_for(client, tokens):
    first = ask(client, tokens["erin"], PTO)
    r = client.post("/api/chat", json={"question": "and how many carry over?",
                                       "conversation_id": first["conversation_id"]}, headers=auth(tokens["erin"]))
    follow = r.json()
    rate(client, tokens["erin"], follow["message_id"], reason="incomplete")
    item = item_for(client, tokens["admin"], follow["message_id"])
    assert item["question"] == "and how many carry over?"
    steps = [s for s in follow["trace"] if s["node"] == "contextualize"]
    if steps and steps[0].get("changed"):  # rewritten into a standalone question
        assert item["understood_as"] == steps[0]["question"]


def test_old_databases_gain_the_review_columns(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE feedback (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, user_id TEXT NOT NULL,"
                  " rating INTEGER NOT NULL, comment TEXT, created_at REAL NOT NULL, UNIQUE(message_id, user_id))")
        c.execute("INSERT INTO feedback VALUES ('f1', 'm1', 'u1', -1, 'meh', 1.0)")
    Database(str(path))
    with sqlite3.connect(path) as c:
        c.row_factory = sqlite3.Row
        row = dict(c.execute("SELECT * FROM feedback").fetchone())
    assert row["status"] == "open" and row["add_to_eval"] == 0 and row["reason"] is None


@pytest.mark.parametrize("method,path", [("patch", "/api/admin/feedback/x"), ("post", "/api/admin/feedback/x/diagnose")])
def test_review_changes_need_the_csrf_token_in_a_browser_session(client, method, path):
    r = client.post("/api/auth/login", json={"email": "admin@helix.example", "password": PASSWORD,
                                             "session": "cookie"})
    assert r.status_code == 200
    try:
        resp = getattr(client, method)(path, **({"json": {"status": "resolved"}} if method == "patch" else {}))
        assert resp.status_code == 403
    finally:
        client.cookies.clear()
