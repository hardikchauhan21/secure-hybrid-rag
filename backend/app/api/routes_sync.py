"""Document sync sources (admins): folders, Git repositories and S3 buckets kept in step with the index."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import get_services, require
from app.security.rbac import Permission, Principal
from app.services import Services
from app.sync import LEASE_SECONDS, SyncEngine, SyncError, check_source, validate_rules

router = APIRouter(prefix="/api/admin/sync", tags=["document sync"])
# rules decide the department and classification of every file, so sources are for those who manage them all
admin = require(Permission.MANAGE_ALL_DEPARTMENTS)


class SyncRule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    match: str = Field(min_length=1, max_length=300)
    department: str
    classification: str


class SyncSourceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80)
    kind: Literal["folder", "git", "s3"]
    location: str = Field(min_length=1, max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    prefix: str | None = Field(default=None, max_length=500)
    endpoint_url: str | None = Field(default=None, max_length=300)
    region: str | None = Field(default=None, max_length=40)
    rules: list[SyncRule] = Field(min_length=1, max_length=100)
    interval_minutes: int = Field(0, ge=0, le=7 * 24 * 60)
    enabled: bool = True
    delete_missing: bool = True


class SyncSourcePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=80)
    location: str | None = Field(default=None, min_length=1, max_length=500)
    branch: str | None = Field(default=None, max_length=200)
    prefix: str | None = Field(default=None, max_length=500)
    endpoint_url: str | None = Field(default=None, max_length=300)
    region: str | None = Field(default=None, max_length=40)
    rules: list[SyncRule] | None = Field(default=None, min_length=1, max_length=100)
    interval_minutes: int | None = Field(default=None, ge=0, le=7 * 24 * 60)
    enabled: bool | None = None
    delete_missing: bool | None = None


class RunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    dry_run: bool = False
    force: bool = False  # apply deletions a run held back


_OPTION_KEYS = ("branch", "prefix", "endpoint_url", "region")


def _source(services: Services, source_id: str) -> dict:
    source = services.db.get_sync_source(source_id)
    if source is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Source not found")
    return source


def _out(services: Services, source: dict) -> dict:
    runs = services.db.list_sync_runs(source["id"], limit=1)
    return {k: v for k, v in source.items() if k != "lease_until"} | {
        "running": bool(source.get("lease_until")), "last_run": runs[0] if runs else None}


def _validate(services: Services, source: dict) -> None:
    try:
        source["rules"] = validate_rules(source["rules"])
        check_source(source, services.settings)
    except SyncError as exc:
        raise HTTPException(422, str(exc)) from exc


@router.get("/sources")
def list_sources(_: Principal = Depends(admin), services: Services = Depends(get_services)) -> list[dict]:
    return [_out(services, s) for s in services.db.list_sync_sources()]


@router.post("/sources", status_code=201)
def create_source(body: SyncSourceIn, principal: Principal = Depends(admin),
                  services: Services = Depends(get_services)) -> dict:
    data = body.model_dump()
    source = {"id": "new", "name": data["name"].strip(), "kind": data["kind"], "location": data["location"].strip(),
              "options": {k: data[k] for k in _OPTION_KEYS if data.get(k)}, "rules": data["rules"]}
    _validate(services, source)
    if any(s["name"] == source["name"] for s in services.db.list_sync_sources()):
        raise HTTPException(status.HTTP_409_CONFLICT, "A source with that name exists")
    sid = services.db.create_sync_source(
        name=source["name"], kind=source["kind"], location=source["location"], options=source["options"],
        rules=source["rules"], interval_minutes=data["interval_minutes"], enabled=data["enabled"],
        delete_missing=data["delete_missing"], created_by=principal.email)
    services.db.audit("sync_source_created", user_id=principal.user_id, user_email=principal.email,
                      details={"source_id": sid, "name": source["name"], "kind": source["kind"],
                               "location": source["location"], "rules": source["rules"]})
    return _out(services, services.db.get_sync_source(sid))


@router.patch("/sources/{source_id}")
def update_source(source_id: str, body: SyncSourcePatch, principal: Principal = Depends(admin),
                  services: Services = Depends(get_services)) -> dict:
    source = _source(services, source_id)
    changes = body.model_dump(exclude_none=True)
    if not changes:
        raise HTTPException(422, "Nothing to change")
    merged = dict(source)
    merged["options"] = {**source["options"], **{k: changes.pop(k) for k in _OPTION_KEYS if k in changes}}
    merged.update({k: v.strip() if isinstance(v, str) else v for k, v in changes.items()})
    _validate(services, merged)
    services.db.update_sync_source(source_id, **{k: merged[k] for k in (*changes, "options", "rules")})
    services.db.audit("sync_source_updated", user_id=principal.user_id, user_email=principal.email,
                      details={"source_id": source_id, "name": merged["name"],
                               "changed": sorted(body.model_dump(exclude_none=True))})
    return _out(services, services.db.get_sync_source(source_id))


@router.delete("/sources/{source_id}", status_code=204)
def delete_source(source_id: str, remove_documents: bool = Query(False), principal: Principal = Depends(admin),
                  services: Services = Depends(get_services)) -> None:
    source = _source(services, source_id)
    removed = []
    if remove_documents:
        for f in services.db.sync_files(source_id).values():
            doc = services.db.current_version(f["doc_id"]) if f.get("doc_id") and f["status"] == "synced" else None
            if doc is not None:
                services.ingestion.delete(doc["id"])
                removed.append(doc["id"])
    services.db.delete_sync_source(source_id)
    services.db.audit("sync_source_deleted", user_id=principal.user_id, user_email=principal.email, doc_ids=removed,
                      details={"source_id": source_id, "name": source["name"], "documents_removed": len(removed)})


@router.post("/sources/{source_id}/run")
def run_source(source_id: str, body: RunRequest, principal: Principal = Depends(admin),
               services: Services = Depends(get_services)) -> dict:
    source = _source(services, source_id)
    if not services.db.lease_sync_source(source_id, LEASE_SECONDS):
        raise HTTPException(status.HTTP_409_CONFLICT, "This source is being synced right now")
    try:
        return SyncEngine(services).run(source, dry_run=body.dry_run, force=body.force, triggered_by=principal.email)
    finally:
        services.db.release_sync_source(source_id)


@router.get("/sources/{source_id}/runs")
def source_runs(source_id: str, limit: int = Query(20, ge=1, le=100), _: Principal = Depends(admin),
                services: Services = Depends(get_services)) -> list[dict]:
    _source(services, source_id)
    return services.db.list_sync_runs(source_id, limit=limit)


@router.get("/sources/{source_id}/files")
def source_files(source_id: str, _: Principal = Depends(admin),
                 services: Services = Depends(get_services)) -> list[dict]:
    _source(services, source_id)
    files = services.db.sync_files(source_id).values()
    return sorted(({k: v for k, v in f.items() if k != "source_id"} for f in files), key=lambda f: f["path"])
