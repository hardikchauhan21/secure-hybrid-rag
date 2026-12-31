"""Document sync from folders, Git repositories and S3 buckets."""

import os
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.retrieval.embeddings import HashEmbedder
from app.services import build_services
from app.sync import FolderConnector, GitConnector, S3Connector, SyncEngine, SyncError, match_rule, run_due

from .conftest import PASSWORD, auth, make_settings

RULES = [
    {"match": "finance/**", "department": "finance", "classification": "confidential"},
    {"match": "hr/**", "department": "hr", "classification": "internal"},
    {"match": "public/*.md", "department": "company", "classification": "public"},
]
LEAVE = "# Leave Policy\n\nNew employees receive 20 days of paid time off per year.\n"
BUDGET = "# Travel Budget\n\nThe FY2027 travel budget for finance is 40,000 dollars.\n"
ADDENDUM = "# Handbook Addendum\n\nThe office is closed on the first Monday of August.\n"


def write(root, path, text):
    p = root / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    st = p.stat()  # bump the modification time, as a real edit would
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


@pytest.fixture
def env(tmp_path):
    share = tmp_path / "sync" / "share"
    write(share, "finance/budget.md", BUDGET)
    write(share, "hr/leave.md", LEAVE)
    write(share, "public/addendum.md", ADDENDUM)
    write(share, "misc/notes.md", "# Notes\n\nNothing to see.\n")  # no rule
    write(share, ".git/config.md", "hidden")                       # hidden folder
    write(share, "hr/~$leave.docx", "office lock file")
    (share / "hr" / "link.md").symlink_to("/etc/hostname")       # could point anywhere
    svc = build_services(make_settings(tmp_path), embedder=HashEmbedder())
    sid = svc.db.create_sync_source(name="Share", kind="folder", location=str(share), rules=RULES,
                                    created_by="admin@helix.example")
    return svc, share, sid


def run(svc, sid, **kw):
    return SyncEngine(svc).run(svc.db.get_sync_source(sid), triggered_by="admin@helix.example", **kw)


def docs(svc):
    return {d["filename"]: d for d in svc.db.list_documents()}


def found(svc, query, depts=("finance", "hr", "company", "legal"), level=3):
    return {h.doc_id for h in svc.store.hybrid_search(query, list(depts), level, limit=10, candidates=40)}


def test_rules():
    assert match_rule(RULES, "finance/2026/q3/report.pdf")["department"] == "finance"
    assert match_rule(RULES, "FINANCE/x.md")["department"] == "finance"  # case-insensitive
    assert match_rule(RULES, "public/a.md")["classification"] == "public"
    assert match_rule(RULES, "public/deeper/a.md") is None  # "*" stays within one folder
    assert match_rule(RULES, "public/a.pdf") is None
    assert match_rule([{"match": "**/*.pdf", "department": "legal", "classification": "internal"}], "a.pdf")


def test_first_sync_previews_then_ingests(env):
    svc, _, sid = env
    preview = run(svc, sid, dry_run=True)
    assert preview["counts"] == {"added": 3, "skipped": 1}
    assert docs(svc) == {}  # a dry run changes nothing
    result = run(svc, sid)
    assert result["status"] == "ok" and result["counts"] == {"added": 3, "skipped": 1}
    d = docs(svc)
    assert (d["budget.md"]["department"], d["budget.md"]["classification"]) == ("finance", "confidential")
    assert d["addendum.md"]["classification"] == "public" and d["leave.md"]["uploaded_by"] == "sync:Share"
    assert d["budget.md"]["id"] in found(svc, "travel budget FY2027")
    skipped = next(i for i in result["items"] if i["action"] == "skipped")
    assert skipped["path"] == "misc/notes.md" and "no rule" in skipped["message"]
    audit = svc.db.list_audit(event_type="sync_run", limit=1)[0]
    assert audit["details"]["counts"]["added"] == 3 and len(audit["doc_ids"]) == 3
    assert svc.db.get_sync_source(sid)["last_status"] == "ok"


def test_unchanged_files_are_not_downloaded(env):
    svc, share, sid = env
    run(svc, sid)
    reads = []
    conn = FolderConnector(str(share), [share.parent])
    original = conn.read
    conn.read = lambda p: reads.append(p) or original(p)
    result = SyncEngine(svc).run(svc.db.get_sync_source(sid), connector=conn)
    assert result["counts"] == {"unchanged": 3, "skipped": 1} and reads == []


def test_edits_become_versions_and_reverts_restore(env):
    svc, share, sid = env
    run(svc, sid)
    v1 = docs(svc)["leave.md"]
    write(share, "hr/leave.md", LEAVE.replace("20 days", "25 days"))
    result = run(svc, sid)
    assert result["counts"]["updated"] == 1
    v2 = docs(svc)["leave.md"]
    assert v2["version"] == 2 and v2["id"] != v1["id"]
    history = svc.db.document_versions(v2["id"])
    assert history[0]["change_note"] == "synced from hr/leave.md"
    assert '"25 days' in str(history[0]["changes"]) or "25 days" in str(history[0]["changes"])
    write(share, "hr/leave.md", LEAVE)  # back to the first content
    result = run(svc, sid)
    assert result["counts"]["restored"] == 1
    assert docs(svc)["leave.md"]["id"] == v1["id"]
    assert v1["id"] in found(svc, "paid time off days new employees") and v2["id"] not in found(svc, "paid time off")


def test_renames_keep_the_document(env):
    svc, share, sid = env
    run(svc, sid)
    before = docs(svc)["addendum.md"]["id"]
    (share / "public" / "addendum.md").rename(share / "public" / "office_closures.md")
    result = run(svc, sid)
    assert result["counts"].get("renamed") == 1 and "deleted" not in result["counts"]
    assert svc.db.sync_files(sid)["public/office_closures.md"]["doc_id"] == before
    assert svc.db.get_document(before)["status"] == "current"


def test_rule_changes_reclassify_or_move(env):
    svc, _, sid = env
    run(svc, sid)
    budget = docs(svc)["budget.md"]
    rules = [dict(RULES[0], classification="internal"), dict(RULES[1], department="legal"), RULES[2]]
    svc.db.update_sync_source(sid, rules=rules)
    result = run(svc, sid)
    assert result["counts"]["reclassified"] == 1 and result["counts"]["moved"] == 1
    d = docs(svc)
    assert d["budget.md"]["id"] == budget["id"] and d["budget.md"]["classification"] == "internal"
    # the index payload changed too: internal clearance in finance now finds it
    assert budget["id"] in found(svc, "travel budget FY2027", depts=("finance",), level=1)
    assert d["leave.md"]["department"] == "legal"
    assert not [x for x in svc.db.list_documents() if x["department"] == "hr"]


def test_deleted_files_leave_the_index_unless_the_source_looks_broken(env):
    svc, share, sid = env
    run(svc, sid)
    (share / "public" / "addendum.md").unlink()
    result = run(svc, sid)
    assert result["counts"].get("deleted") == 1 and "addendum.md" not in docs(svc)
    # the share comes back empty (an unmounted drive): nothing is deleted until someone forces it
    for path in ("finance/budget.md", "hr/leave.md"):
        (share / path).unlink()
    held = run(svc, sid)
    assert held["status"] == "held" and held["counts"] == {"kept": 2, "skipped": 1}
    assert "run with force" in held["message"] and len(docs(svc)) == 2
    forced = run(svc, sid, force=True)
    assert forced["counts"]["deleted"] == 2 and docs(svc) == {}
    # with deleting turned off, documents stay
    write(share, "hr/leave.md", LEAVE)
    run(svc, sid)
    svc.db.update_sync_source(sid, delete_missing=False)
    (share / "hr/leave.md").unlink()
    assert run(svc, sid, force=True)["counts"].get("kept") == 1 and "leave.md" in docs(svc)


def test_a_file_no_rule_matches_any_more_leaves_the_index(env):
    svc, _, sid = env
    run(svc, sid)
    svc.db.update_sync_source(sid, rules=RULES[:2])
    result = run(svc, sid)
    assert result["counts"]["skipped"] == 2 and "addendum.md" not in docs(svc)


def test_duplicates_and_bad_files_are_reported_not_fatal(env):
    svc, share, sid = env
    write(share, "hr/leave_copy.md", LEAVE)
    write(share, "hr/broken.pdf", "not a pdf")
    result = run(svc, sid)
    assert result["status"] == "partial"
    assert result["counts"]["duplicate"] == 1 and result["counts"]["failed"] == 1 and result["counts"]["added"] == 3
    assert svc.db.list_sync_runs(sid)[0]["status"] == "partial"


def test_folder_sources_stay_inside_the_sync_roots(tmp_path):
    (tmp_path / "sync").mkdir()
    with pytest.raises(SyncError, match="must be inside"):
        FolderConnector("/etc", [tmp_path / "sync"])
    with pytest.raises(SyncError, match="must be inside"):
        FolderConnector(str(tmp_path / "sync" / ".." / ".."), [tmp_path / "sync"])
    escape = tmp_path / "sync" / "escape"
    escape.symlink_to("/etc", target_is_directory=True)
    with pytest.raises(SyncError, match="must be inside"):
        FolderConnector(str(escape), [tmp_path / "sync"])  # a symlinked source folder resolves outside


def test_scheduler_runs_due_sources_once(env):
    svc, _, sid = env
    assert run_due(svc) == []  # no interval: only by hand
    svc.db.update_sync_source(sid, interval_minutes=60)
    assert [r["counts"]["added"] for r in run_due(svc)] == [3]
    assert run_due(svc) == []  # not due again yet
    svc.db.update_sync_source(sid, last_run_at=time.time() - 3700)
    assert svc.db.lease_sync_source(sid, 60)  # another replica is running it
    assert run_due(svc) == []
    svc.db.release_sync_source(sid)
    assert len(run_due(svc)) == 1


# ------------------------------------------------------------------ Git
def git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
                        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"})


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_repository_source(tmp_path):
    repo = tmp_path / "repo"
    write(repo, "hr/leave.md", LEAVE)
    write(repo, "finance/budget.md", BUDGET)
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", ".", cwd=repo)
    git("commit", "-q", "-m", "first", cwd=repo)
    svc = build_services(make_settings(tmp_path, sync_git_allow_file_urls=True), embedder=HashEmbedder())
    sid = svc.db.create_sync_source(name="Repo", kind="git", location=f"file://{repo}", options={"branch": "main"},
                                    rules=RULES, created_by="admin@helix.example")
    assert run(svc, sid)["counts"] == {"added": 2}
    write(repo, "hr/leave.md", LEAVE.replace("20 days", "22 days"))
    (repo / "finance" / "budget.md").unlink()
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "second", cwd=repo)
    result = run(svc, sid)
    assert result["counts"] == {"updated": 1, "deleted": 1}
    assert run(svc, sid)["counts"] == {"unchanged": 1}
    with pytest.raises(SyncError, match="https://"):
        GitConnector(f"file://{repo}", "main", tmp_path / "c")  # file:// only when allowed
    for url, branch in (("https://example.com/r.git", "--upload-pack=x"), ("ext::sh -c x", "main"),
                        ("https://example.com/r .git", "main")):
        with pytest.raises(SyncError):
            GitConnector(url, branch, tmp_path / "c")


# ------------------------------------------------------------------ S3
def test_s3_bucket_source(tmp_path, monkeypatch):
    boto3 = pytest.importorskip("boto3")
    moto = pytest.importorskip("moto")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with moto.mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1")
        s3.create_bucket(Bucket="helix-docs")
        s3.put_object(Bucket="helix-docs", Key="policies/hr/leave.md", Body=LEAVE.encode())
        s3.put_object(Bucket="helix-docs", Key="policies/finance/budget.md", Body=BUDGET.encode())
        s3.put_object(Bucket="helix-docs", Key="other/hr/x.md", Body=b"# outside the prefix")
        svc = build_services(make_settings(tmp_path), embedder=HashEmbedder())
        sid = svc.db.create_sync_source(name="Bucket", kind="s3", location="helix-docs",
                                        options={"prefix": "policies"}, rules=RULES, created_by="a@helix.example")
        conn = S3Connector("helix-docs", prefix="policies", client=s3)
        engine = SyncEngine(svc)
        assert engine.run(svc.db.get_sync_source(sid), connector=conn)["counts"] == {"added": 2}
        s3.put_object(Bucket="helix-docs", Key="policies/hr/leave.md", Body=LEAVE.replace("20", "21").encode())
        assert engine.run(svc.db.get_sync_source(sid), connector=conn)["counts"] == {"updated": 1, "unchanged": 1}
    with pytest.raises(SyncError, match="bucket"):
        S3Connector("Bad_Bucket!", client=object())


# ------------------------------------------------------------------ API
@pytest.fixture
def api(tmp_path):
    share = tmp_path / "sync" / "share"
    write(share, "hr/leave.md", LEAVE)
    write(share, "finance/budget.md", BUDGET)
    svc = build_services(make_settings(tmp_path, sync_scheduler=False), embedder=HashEmbedder())
    with TestClient(create_app(svc.settings, services=svc)) as client:
        tokens = {n: client.post("/api/auth/login", json={"email": f"{n}@helix.example", "password": PASSWORD})
                  .json()["access_token"] for n in ("admin", "bob")}
        yield client, svc, share, tokens


def test_sync_api(api):
    client, svc, share, t = api
    h = auth(t["admin"])
    body = {"name": "HR share", "kind": "folder", "location": str(share), "rules": RULES, "interval_minutes": 60}
    for bad in ({"location": "/etc"}, {"rules": [{"match": "x/**", "department": "nope",
                                                   "classification": "internal"}]},
                {"rules": [{"match": "x/**", "department": "hr", "classification": "secret"}]}, {"rules": []},
                {"kind": "git", "location": "http://example.com/r.git"},
                {"kind": "s3", "location": "Bad Bucket"}, {"kind": "ftp"}):
        assert client.post("/api/admin/sync/sources", json=body | bad, headers=h).status_code == 422, bad
    # bob manages HR, but sources decide every department's documents
    assert client.post("/api/admin/sync/sources", json=body, headers=auth(t["bob"])).status_code == 403
    assert client.get("/api/admin/sync/sources", headers=auth(t["bob"])).status_code == 403
    created = client.post("/api/admin/sync/sources", json=body, headers=h)
    assert created.status_code == 201, created.text
    sid = created.json()["id"]
    assert client.post("/api/admin/sync/sources", json=body, headers=h).status_code == 409  # same name

    preview = client.post(f"/api/admin/sync/sources/{sid}/run", json={"dry_run": True}, headers=h).json()
    assert preview["counts"] == {"added": 2} and preview["dry_run"]
    result = client.post(f"/api/admin/sync/sources/{sid}/run", json={}, headers=h).json()
    assert result["counts"] == {"added": 2}
    listed = {d["filename"]: d for d in client.get("/api/documents", headers=h).json()}
    leave = listed["leave.md"]
    assert leave["synced_from"] == {"source_id": sid, "source": "HR share", "path": "hr/leave.md"}

    # a synced document changes in its source, not here
    files = {"file": ("leave.md", b"# Leave\n\nOther text entirely here.", "text/markdown")}
    r = client.post("/api/documents", files=files, data={"department": "hr", "classification": "internal",
                                                         "replaces": leave["id"]}, headers=h)
    assert r.status_code == 409 and "synced from 'HR share'" in r.json()["detail"]
    assert client.delete(f"/api/documents/{leave['id']}", headers=h).status_code == 409
    assert client.patch(f"/api/documents/{leave['id']}", json={"review_by": "2099-01-01"}, headers=h).status_code == 200

    assert client.patch(f"/api/admin/sync/sources/{sid}", json={}, headers=h).status_code == 422
    patched = client.patch(f"/api/admin/sync/sources/{sid}", json={"enabled": False, "interval_minutes": 0},
                           headers=h).json()
    assert patched["enabled"] is False and patched["last_run"]["counts"] == {"added": 2}
    runs = client.get(f"/api/admin/sync/sources/{sid}/runs", headers=h).json()
    assert [r["dry_run"] for r in runs] == [False, True]
    paths = [f["path"] for f in client.get(f"/api/admin/sync/sources/{sid}/files", headers=h).json()]
    assert paths == ["finance/budget.md", "hr/leave.md"]

    assert svc.db.lease_sync_source(sid, 60)
    assert client.post(f"/api/admin/sync/sources/{sid}/run", json={}, headers=h).status_code == 409
    svc.db.release_sync_source(sid)

    assert client.delete(f"/api/admin/sync/sources/{sid}?remove_documents=true", headers=h).status_code == 204
    assert client.get("/api/documents", headers=h).json() == []
    assert client.get(f"/api/admin/sync/sources/{sid}/runs", headers=h).status_code == 404
    events = {e["event_type"] for e in svc.db.list_audit(limit=50)}
    assert {"sync_source_created", "sync_source_updated", "sync_run", "sync_source_deleted"} <= events
