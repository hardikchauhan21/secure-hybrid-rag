"""Anchoring the audit chain in write-once storage (docs/SECURITY.md#audit-anchors).

The audit log is a hash chain keyed with a secret held outside the database: editing a row breaks every later
link. Someone who has the database *and* the key could still rewrite history and re-forge the whole chain, and it
would verify. Anchors close that gap. Every so often the newest row's id and hash are written to an S3 bucket
with **Object Lock** (WORM: write once, read many), in compliance mode by default, so nobody, the bucket owner
included, can change or delete an anchor until its retention date. A rewritten chain no longer matches the
anchors written before the rewrite.

Works with AWS S3 and S3-compatible stores that implement Object Lock (MinIO, Ceph, Wasabi…). Credentials come
from the server's environment or instance role, as boto3 finds them; the bucket must have Object Lock enabled.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import socket
import time

from app.db import Database

logger = logging.getLogger(__name__)
SETTING = "audit_anchor"  # kv_settings: when the last anchor was written


class AnchorError(RuntimeError):
    pass


class AuditAnchors:
    def __init__(self, db: Database, bucket: str, *, prefix: str = "audit-anchors/", endpoint_url: str | None = None,
                 region: str | None = None, retention_days: int = 2555, mode: str = "COMPLIANCE", client=None):
        if mode not in ("COMPLIANCE", "GOVERNANCE"):
            raise ValueError("anchor lock mode must be COMPLIANCE or GOVERNANCE")
        if endpoint_url and not endpoint_url.startswith(("https://", "http://")):
            raise ValueError("anchor endpoint must be an http(s) URL")
        self.db, self.bucket, self.mode, self.retention_days = db, bucket, mode, retention_days
        self.prefix = prefix if not prefix or prefix.endswith("/") else prefix + "/"
        if client is None:
            import boto3

            client = boto3.client("s3", endpoint_url=endpoint_url or None, region_name=region or None)
        self.s3 = client

    # ---------------------------------------------------------------- write
    def publish(self, *, force: bool = False) -> dict | None:
        """Write an anchor for the newest audit row, unless it is already anchored. Returns what was written."""
        head = self.db.audit_head()
        if head is None or not head["row_hash"]:
            return None
        last = (self.db.get_setting(SETTING) or {}).get("value") or {}
        if not force and last.get("through_id") == head["id"]:
            return None
        now = dt.datetime.now(dt.UTC)
        body = {"through_id": head["id"], "row_hash": head["row_hash"], "row_ts": head["ts"],
                "anchored_at": now.isoformat(), "server": socket.gethostname()}
        key = f"{self.prefix}{head['id']:012d}.json"
        try:
            self.s3.put_object(
                Bucket=self.bucket, Key=key, Body=json.dumps(body, sort_keys=True).encode(),
                ContentType="application/json", ObjectLockMode=self.mode,
                ObjectLockRetainUntilDate=now + dt.timedelta(days=self.retention_days), ChecksumAlgorithm="SHA256")
        except Exception as exc:
            raise AnchorError(f"could not write the anchor: {type(exc).__name__}") from exc
        self.db.put_setting(SETTING, {"through_id": head["id"], "key": key, "at": time.time()}, "anchor")
        return {"key": key, **body}

    def due(self, interval_minutes: int) -> bool:
        last = (self.db.get_setting(SETTING) or {}).get("value") or {}
        return time.time() - float(last.get("at") or 0) >= interval_minutes * 60

    # ---------------------------------------------------------------- check
    def _anchors(self, limit: int) -> list[str]:
        keys: list[str] = []
        token = None
        while len(keys) < limit:
            kw = {"Bucket": self.bucket, "Prefix": self.prefix, "MaxKeys": min(1000, limit - len(keys))}
            if token:
                kw["ContinuationToken"] = token
            page = self.s3.list_objects_v2(**kw)
            keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".json")]
            if not page.get("IsTruncated"):
                break
            token = page.get("NextContinuationToken")
        return keys

    def verify(self, *, limit: int = 2000) -> dict:
        """Compare every anchor with the audit log as it is now.

        ``matched``: the row still has the anchored hash. ``pruned``: the row was removed by audit retention, which
        is expected (the pruning anchor still matches if it is the same row). ``mismatched`` / ``missing``: the
        history the anchor recorded is gone: the log was rewritten or rows were deleted outside retention.
        ``unlocked``: an anchor without an Object Lock retention, which proves nothing."""
        try:
            keys = self._anchors(limit)
            anchors = []
            for key in keys:
                obj = self.s3.get_object(Bucket=self.bucket, Key=key)
                data = json.loads(obj["Body"].read())
                locked = bool(obj.get("ObjectLockMode")) and obj.get("ObjectLockRetainUntilDate") is not None
                anchors.append((key, data, locked))
        except Exception as exc:
            raise AnchorError(f"could not read the anchors: {type(exc).__name__}") from exc
        ids = [int(a[1]["through_id"]) for a in anchors]
        found, pruning = self.db.audit_hashes(ids)
        pruned_through = int(pruning["through_id"]) if pruning else 0
        result = {"anchors": len(anchors), "matched": 0, "pruned": 0, "mismatched": [], "missing": [],
                  "unlocked": [], "latest": None}
        for key, data, locked in anchors:
            rid, expected = int(data["through_id"]), data["row_hash"]
            if not locked:
                result["unlocked"].append(key)
            if rid in found:
                if found[rid] == expected:
                    result["matched"] += 1
                else:
                    result["mismatched"].append({"key": key, "row_id": rid})
            elif rid <= pruned_through:
                if rid == pruned_through and pruning and pruning["last_hash"] != expected:
                    result["mismatched"].append({"key": key, "row_id": rid})
                else:
                    result["pruned"] += 1
            else:
                result["missing"].append({"key": key, "row_id": rid})
            if result["latest"] is None or rid > result["latest"]["through_id"]:
                result["latest"] = {"through_id": rid, "anchored_at": data.get("anchored_at")}
        result["valid"] = not (result["mismatched"] or result["missing"] or result["unlocked"])
        return result


def build_anchors(settings, db: Database) -> AuditAnchors | None:
    if not settings.audit_anchor_bucket:
        return None
    return AuditAnchors(db, settings.audit_anchor_bucket, prefix=settings.audit_anchor_prefix,
                        endpoint_url=settings.audit_anchor_endpoint_url, region=settings.audit_anchor_region,
                        retention_days=settings.audit_anchor_retention_days, mode=settings.audit_anchor_mode)
