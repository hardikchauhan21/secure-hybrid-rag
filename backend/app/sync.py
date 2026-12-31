"""Document sync: keep the index in step with a folder, a Git repository or an S3 bucket.

Each source has **rules** that give a file its department and classification from its path, first match wins
(``finance/** → finance, confidential``). A file no rule matches is skipped, never guessed. A run compares the
source with what was synced last time:

* a new file is ingested;
* a changed file becomes a **new version** of its document (or, if it went back to an earlier version's
  content, that version is restored);
* a file whose rule now gives another classification is reclassified in place, another department re-ingested;
* a renamed file keeps its document;
* a deleted file's document leaves the index, unless the source looks broken: no files at all, or more than
  ``sync_max_delete_fraction`` of them gone, holds the deletions until someone runs it with ``force``.

Files are only downloaded when their tag (size and modification time, Git blob id, S3 ETag) changed. A dry run
reports what would happen and changes nothing. Credentials are never stored: Git and S3 use the server's own
(environment, credential helper, instance role).
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Protocol

from app.ingestion.parsers import SUPPORTED_EXTENSIONS
from app.ingestion.pipeline import DuplicateDocument, VersionConflict
from app.security.rbac import DEPARTMENTS, Classification

logger = logging.getLogger(__name__)

KINDS = ("folder", "git", "s3")
LEASE_SECONDS = 15 * 60
_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]{0,199}$")


class SyncError(ValueError):
    """A source that can't be read or is misconfigured."""


# ------------------------------------------------------------------------------------------------ rules
def _glob_regex(pattern: str) -> re.Pattern:
    """``**`` any number of folders, ``*`` and ``?`` within one path segment; case-insensitive."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(f"^{out}$", re.IGNORECASE)


def validate_rules(rules: list[dict]) -> list[dict]:
    clean = []
    for r in rules:
        match = str(r.get("match", "")).strip().lstrip("/")
        if not match or len(match) > 300:
            raise SyncError("Every rule needs a path pattern (e.g. finance/**)")
        if r.get("department") not in DEPARTMENTS:
            raise SyncError(f"Unknown department in rule {match!r}")
        try:
            level = Classification.parse(str(r.get("classification", "")))
        except ValueError as exc:
            raise SyncError(f"Unknown classification in rule {match!r}") from exc
        clean.append({"match": match, "department": r["department"], "classification": level.label})
    return clean


def match_rule(rules: list[dict], path: str) -> dict | None:
    return next((r for r in rules if _glob_regex(r["match"]).match(path)), None)


# ------------------------------------------------------------------------------------------------ connectors
@dataclass
class RemoteFile:
    path: str  # relative, "/"-separated
    size: int
    tag: str   # changes whenever the content may have


class Connector(Protocol):
    def list(self) -> list[RemoteFile]: ...
    def read(self, path: str) -> bytes: ...


def _wanted(path: str) -> bool:
    parts = PurePosixPath(path).parts
    name = parts[-1] if parts else ""
    return (PurePosixPath(name).suffix.lower() in SUPPORTED_EXTENSIONS
            and not any(p.startswith(".") for p in parts) and not name.startswith("~$"))


class FolderConnector:
    """A directory on the server (a mounted share). It must be inside one of the allowed sync roots."""

    def __init__(self, location: str, roots: list[Path]):
        root = Path(location).expanduser().resolve()
        allowed = [Path(r).expanduser().resolve() for r in roots]
        if not any(root == a or a in root.parents for a in allowed):
            raise SyncError(f"Folder sources must be inside {', '.join(str(a) for a in allowed) or 'SYNC_ROOTS'}")
        if not root.is_dir():
            raise SyncError(f"Folder not found: {root}")
        self.root = root

    def list(self) -> list[RemoteFile]:
        out = []
        for dirpath, dirnames, filenames in os.walk(self.root, followlinks=False):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink():  # could point anywhere on the server
                    continue
                rel = full.relative_to(self.root).as_posix()
                if _wanted(rel):
                    st = full.stat()
                    out.append(RemoteFile(rel, st.st_size, f"{st.st_size}:{st.st_mtime_ns}"))
        return out

    def read(self, path: str) -> bytes:
        full = (self.root / path).resolve()
        if self.root not in full.parents or full.is_symlink():
            raise SyncError(f"Refusing to read outside the folder: {path}")
        return full.read_bytes()


class GitConnector:
    """A Git repository branch, cloned shallowly into the data folder and updated on each run."""

    def __init__(self, url: str, branch: str, cache: Path, *, allow_file: bool = False, timeout: int = 180):
        allowed = ("https://", "file://") if allow_file else ("https://",)
        if not url.startswith(allowed) or any(c.isspace() for c in url):
            raise SyncError("Repository URL must start with https://" + (" or file://" if allow_file else ""))
        if not _BRANCH_RE.match(branch or "") or ".." in branch:
            raise SyncError("Invalid branch name")
        self.url, self.branch, self.cache, self.timeout = url, branch, cache, timeout
        self.git = shutil.which("git") or "git"
        self.env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https:file" if allow_file
                    else "https", "GIT_CONFIG_NOSYSTEM": "1"}
        self._files: dict[str, str] = {}

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        try:
            # an argument list, no shell; the URL and branch are validated, and the URL comes after "--"
            done = subprocess.run([self.git, *args], cwd=cwd, env=self.env, capture_output=True,  # noqa: S603
                                  text=True, timeout=self.timeout, check=False)
        except subprocess.TimeoutExpired as exc:
            raise SyncError("Git timed out") from exc
        if done.returncode != 0:
            raise SyncError(f"git {args[0]} failed: {done.stderr.strip()[-300:]}")
        return done.stdout

    def list(self) -> list[RemoteFile]:
        if (self.cache / ".git").is_dir():
            self._git("fetch", "--depth", "1", "--no-tags", "origin", self.branch, cwd=self.cache)
            self._git("reset", "--hard", "--quiet", "FETCH_HEAD", cwd=self.cache)
        else:
            shutil.rmtree(self.cache, ignore_errors=True)
            self.cache.parent.mkdir(parents=True, exist_ok=True)
            self._git("clone", "--depth", "1", "--single-branch", "--no-tags", "--branch", self.branch, "--",
                      self.url, str(self.cache))
        out = []
        # mode type id size<TAB>path; only plain files (no symlinks, no submodules)
        for line in self._git("ls-tree", "-r", "-l", "-z", "HEAD", cwd=self.cache).split("\0"):
            if not line:
                continue
            meta, path = line.split("\t", 1)
            mode, kind, blob, size = meta.split()
            if kind == "blob" and mode in ("100644", "100755") and _wanted(path):
                self._files[path] = blob
                out.append(RemoteFile(path, int(size), blob))
        return out

    def read(self, path: str) -> bytes:
        if path not in self._files:
            raise SyncError(f"Not in the repository: {path}")
        return (self.cache / path).read_bytes()


class S3Connector:
    """An S3 bucket (or any S3-compatible store: MinIO, R2…) under an optional prefix.

    Credentials come from the server's environment or instance role, as boto3 finds them; never from the
    database.
    """

    def __init__(self, bucket: str, *, prefix: str = "", endpoint_url: str | None = None, region: str | None = None,
                 client=None):
        if not re.match(r"^[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]$", bucket or ""):
            raise SyncError("Invalid bucket name")
        if endpoint_url and not endpoint_url.startswith(("https://", "http://")):
            raise SyncError("Endpoint URL must start with https:// or http://")
        self.bucket, self.prefix = bucket, prefix.strip("/") + "/" if prefix.strip("/") else ""
        if client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - boto3 is in requirements.txt
                raise SyncError("S3 sources need boto3 (pip install boto3)") from exc
            client = boto3.client("s3", endpoint_url=endpoint_url or None, region_name=region or None)
        self.client = client

    def list(self) -> list[RemoteFile]:
        out = []
        try:
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix):
                for obj in page.get("Contents", []):
                    rel = obj["Key"][len(self.prefix):]
                    if rel and not rel.endswith("/") and _wanted(rel):
                        out.append(RemoteFile(rel, int(obj["Size"]), obj["ETag"].strip('"')))
        except SyncError:
            raise
        except Exception as exc:
            raise SyncError(f"S3 listing failed: {type(exc).__name__}: {str(exc)[:200]}") from exc
        return out

    def read(self, path: str) -> bytes:
        try:
            return self.client.get_object(Bucket=self.bucket, Key=self.prefix + path)["Body"].read()
        except Exception as exc:
            raise SyncError(f"S3 download failed: {type(exc).__name__}") from exc


def connector_for(source: dict, settings) -> Connector:
    kind, location, options = source["kind"], source["location"], source.get("options") or {}
    if kind == "folder":
        return FolderConnector(location, settings.sync_roots or [settings.data_dir / "sync"])
    if kind == "git":
        return GitConnector(location, options.get("branch") or "main",
                            settings.data_dir / "sync_cache" / source["id"],
                            allow_file=settings.sync_git_allow_file_urls)
    if kind == "s3":
        return S3Connector(location, prefix=options.get("prefix") or "", endpoint_url=options.get("endpoint_url"),
                           region=options.get("region"))
    raise SyncError(f"Unknown source kind {kind!r}")


def check_source(source: dict, settings) -> None:
    """Validate a source's settings without reading it (Git and S3 aren't contacted)."""
    if source["kind"] not in KINDS:
        raise SyncError(f"Kind must be one of {KINDS}")
    if source["kind"] == "folder":
        connector_for(source, settings)
    elif source["kind"] == "git":
        GitConnector(source["location"], (source.get("options") or {}).get("branch") or "main", Path("/nonexistent"),
                     allow_file=settings.sync_git_allow_file_urls)
    else:
        S3Connector(source["location"], prefix=(source.get("options") or {}).get("prefix") or "",
                    endpoint_url=(source.get("options") or {}).get("endpoint_url"), client=object())
    validate_rules(source.get("rules") or [])


# ------------------------------------------------------------------------------------------------ the run
@dataclass
class Report:
    dry_run: bool
    status: str = "ok"
    message: str | None = None
    items: list[dict] = field(default_factory=list)

    def add(self, action: str, path: str, **extra) -> None:
        self.items.append({"action": action, "path": path, **{k: v for k, v in extra.items() if v is not None}})

    @property
    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for item in self.items:
            out[item["action"]] = out.get(item["action"], 0) + 1
        return out

    def to_dict(self) -> dict:
        return {"dry_run": self.dry_run, "status": self.status, "message": self.message, "counts": self.counts,
                "items": [i for i in self.items if i["action"] != "unchanged"]}


class SyncEngine:
    def __init__(self, services):
        self.db, self.ingestion, self.settings = services.db, services.ingestion, services.settings

    def run(self, source: dict, *, dry_run: bool = False, force: bool = False, triggered_by: str = "schedule",
            connector: Connector | None = None) -> dict:
        report = Report(dry_run)
        run_id = self.db.start_sync_run(source["id"], dry_run=dry_run, triggered_by=triggered_by)
        try:
            self._run(source, report, connector or connector_for(source, self.settings), dry_run, force)
        except SyncError as exc:
            report.status, report.message = "failed", str(exc)
        except Exception as exc:  # never leave a run "running"
            logger.exception("sync of %s failed", source["name"])
            report.status, report.message = "failed", f"{type(exc).__name__}: {str(exc)[:200]}"
        if report.status == "ok" and any(i["action"] == "failed" for i in report.items):
            report.status = "partial"
        result = report.to_dict()
        self.db.finish_sync_run(run_id, status=report.status, message=report.message, counts=result["counts"],
                                items=result["items"])
        if not dry_run:
            self.db.update_sync_source(source["id"], last_run_at=time.time(), last_status=report.status)
            changed = [i["doc_id"] for i in report.items if i.get("doc_id") and i["action"] not in
                       ("unchanged", "skipped", "failed", "duplicate")]
            self.db.audit("sync_run", severity="warning" if report.status != "ok" else "info",
                          user_email=triggered_by if "@" in triggered_by else None, doc_ids=changed[:200],
                          details={"source": source["name"], "source_id": source["id"], "status": report.status,
                                   "counts": result["counts"], "message": report.message})
        return result | {"run_id": run_id}

    # -------------------------------------------------------------------------------------------
    def _run(self, source: dict, report: Report, conn: Connector, dry_run: bool, force: bool) -> None:
        sid, rules = source["id"], validate_rules(source.get("rules") or [])
        known = self.db.sync_files(sid)
        files = conn.list()
        if len(files) > self.settings.sync_max_files:
            raise SyncError(f"The source has {len(files)} files; the limit is {self.settings.sync_max_files}")
        present = {f.path for f in files}
        gone = [p for p, k in known.items() if p not in present and k["status"] == "synced" and k["doc_id"]]

        # renames: a new path with exactly the content of a vanished one, in the same department
        vanished_by_sha = {known[p]["sha256"]: p for p in gone if known[p]["sha256"]}
        renamed: set[str] = set()

        for f in sorted(files, key=lambda x: x.path):
            rule = match_rule(rules, f.path)
            prev = known.get(f.path)
            if rule is None:
                report.add("skipped", f.path, message="no rule matches this path")
                if not dry_run:
                    self._forget(sid, f.path, prev, "no rule matches this path")
                continue
            if f.size > self.ingestion.max_bytes:
                report.add("failed", f.path, message=f"larger than {self.settings.max_upload_mb} MB")
                continue
            dept, cls = rule["department"], rule["classification"]
            doc = self.db.current_version(prev["doc_id"]) if prev and prev.get("doc_id") else None
            same_place = doc is not None and doc["department"] == dept
            if (doc and prev["tag"] == f.tag and prev["status"] == "synced" and same_place
                    and doc["classification"] == cls):
                report.add("unchanged", f.path, doc_id=doc["id"])
                continue
            try:
                data = conn.read(f.path)
            except SyncError as exc:
                report.add("failed", f.path, message=str(exc))
                continue
            sha = hashlib.sha256(data).hexdigest()
            item = {"department": dept, "classification": cls}

            if doc and same_place and sha == doc["sha256"]:
                if doc["classification"] != cls:
                    report.add("reclassified", f.path, doc_id=doc["id"], message=f"{doc['classification']} → {cls}",
                               **item)
                    if not dry_run:
                        self.ingestion.reclassify(doc["id"], cls)
                else:
                    report.add("unchanged", f.path, doc_id=doc["id"])
                if not dry_run:
                    self.db.put_sync_file(sid, f.path, tag=f.tag, sha256=sha, doc_id=doc["id"], status="synced",
                                          **item)
                continue

            if doc is None and sha in vanished_by_sha:
                old_path = vanished_by_sha.pop(sha)
                old = self.db.current_version(known[old_path]["doc_id"])
                if old and old["department"] == dept and old["classification"] == cls:
                    renamed.add(old_path)
                    report.add("renamed", f.path, doc_id=old["id"], message=f"from {old_path}", **item)
                    if not dry_run:
                        self.db.drop_sync_file(sid, old_path)
                        self.db.put_sync_file(sid, f.path, tag=f.tag, sha256=sha, doc_id=old["id"],
                                              status="synced", **item)
                    continue

            if dry_run:
                action = "updated" if same_place else "moved" if doc else "added"
                report.add(action, f.path, doc_id=doc["id"] if doc else None, **item)
                continue
            self._apply(sid, f, data, sha, doc, same_place, prev, report, item, triggered=source["name"])

        # deletions, held when the source suddenly looks empty or mostly gone
        to_delete = [p for p in gone if p not in renamed]
        tracked = sum(1 for k in known.values() if k["status"] == "synced")
        if to_delete and source.get("delete_missing", True):
            too_many = (not files or (len(to_delete) == tracked and tracked > 1)
                        or len(to_delete) > max(2, self.settings.sync_max_delete_fraction * tracked))
            if too_many and not force:
                report.status = "held"
                report.message = (f"{len(to_delete)} of {tracked} synced files are gone from the source"
                                  + (" (it lists no files at all)" if not files else "")
                                  + ". Their documents were kept: check the source, then run with force to delete.")
                for p in to_delete:
                    report.add("kept", p, doc_id=known[p]["doc_id"], message="gone from the source; held",
                               **_was(known[p]))
            else:
                for p in to_delete:
                    doc = self.db.current_version(known[p]["doc_id"])
                    report.add("deleted", p, doc_id=known[p]["doc_id"], **_was(known[p]))
                    if not dry_run:
                        if doc is not None:
                            self.ingestion.delete(doc["id"])
                        self.db.drop_sync_file(sid, p)
        elif to_delete:
            for p in to_delete:
                report.add("kept", p, doc_id=known[p]["doc_id"], message="gone from the source; deleting is off",
                           **_was(known[p]))
        for p, k in known.items():  # forget skipped/failed files that are gone
            if p not in present and k["status"] != "synced" and not dry_run:
                self.db.drop_sync_file(sid, p)

    def _apply(self, sid: str, f: RemoteFile, data: bytes, sha: str, doc: dict | None, same_place: bool,
               prev: dict | None, report: Report, item: dict, triggered: str) -> None:
        name = PurePosixPath(f.path).name
        uploaded_by = f"sync:{triggered}"
        try:
            if doc and same_place:
                # back to an earlier version's content: restore it instead of a duplicate version
                earlier = next((v for v in self.db.document_versions(doc["id"])
                                if v["sha256"] == sha and v["status"] != "current"), None)
                if earlier is not None:
                    restored = self.ingestion.restore(earlier["id"])
                    if restored["classification"] != item["classification"]:
                        self.ingestion.reclassify(restored["id"], item["classification"])
                    report.add("restored", f.path, doc_id=restored["id"], message=f"version {restored['version']}",
                               **item)
                    self.db.put_sync_file(sid, f.path, tag=f.tag, sha256=sha, doc_id=restored["id"], status="synced",
                                          **item)
                    return
                result = self.ingestion.ingest(name, data, department=item["department"],
                                               classification=item["classification"], uploaded_by=uploaded_by,
                                               title=doc["title"], replaces=doc["id"],
                                               change_note=f"synced from {f.path}")
                report.add("updated", f.path, doc_id=result.doc_id, message=f"version {result.version}", **item)
            else:
                if doc is not None:  # its rule now puts it in another department: versions can't cross
                    self.ingestion.delete(doc["id"])
                result = self.ingestion.ingest(name, data, department=item["department"],
                                               classification=item["classification"], uploaded_by=uploaded_by)
                report.add("moved" if doc else "added", f.path, doc_id=result.doc_id,
                           message=f"from {doc['department']}" if doc else None, **item)
            self.db.put_sync_file(sid, f.path, tag=f.tag, sha256=sha, doc_id=result.doc_id, status="synced", **item)
        except DuplicateDocument as exc:
            msg = f"same content as '{exc.existing['title']}'"
            report.add("duplicate", f.path, doc_id=exc.existing["id"], message=msg, **item)
            self.db.put_sync_file(sid, f.path, tag=f.tag, sha256=sha, status="duplicate", message=msg, **item)
        except (VersionConflict, ValueError) as exc:
            report.add("failed", f.path, message=str(exc)[:300], **item)
            self.db.put_sync_file(sid, f.path, tag=None, sha256=sha, doc_id=prev.get("doc_id") if prev else None,
                                  status="failed", message=str(exc)[:300], **item)

    def _forget(self, sid: str, path: str, prev: dict | None, message: str) -> None:
        """A file no rule matches any more: its document leaves the index, like a deleted file."""
        if prev and prev.get("doc_id") and prev["status"] == "synced":
            doc = self.db.current_version(prev["doc_id"])
            if doc is not None:
                self.ingestion.delete(doc["id"])
        self.db.put_sync_file(sid, path, status="skipped", message=message)


def _was(row: dict) -> dict:
    return {"department": row.get("department"), "classification": row.get("classification")}


def run_due(services, now: float | None = None) -> list[dict]:
    """Run every enabled source whose interval has passed; one replica per source (a lease in the database)."""
    now = now or time.time()
    results = []
    for source in services.db.list_sync_sources():
        if not source["enabled"] or source["interval_minutes"] <= 0:
            continue
        if source["last_run_at"] and now - source["last_run_at"] < source["interval_minutes"] * 60:
            continue
        if not services.db.lease_sync_source(source["id"], LEASE_SECONDS):
            continue
        try:
            results.append(SyncEngine(services).run(source) | {"source": source["name"]})
        finally:
            services.db.release_sync_source(source["id"])
    return results
