"""Answer cache: how often it answers, how much time it saves, and a way to empty it."""

from __future__ import annotations

import json
import statistics
import time

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.api.deps import get_services, require
from app.security.rbac import Permission, Principal
from app.services import Services

router = APIRouter(prefix="/api/admin/cache", tags=["cache"])


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


@router.get("")
def cache_stats(days: int = Query(7, ge=1, le=90), _: Principal = Depends(require(Permission.VIEW_AUDIT)),
                services: Services = Depends(get_services)) -> dict:
    """Live entries, and over the last ``days``: answered questions, hit rate and latency with and without it."""
    if services.cache is None:
        return {"enabled": False}
    rows = services.db.chat_audit_rows(time.time() - days * 86400)
    by_status: dict[str, list[float]] = {}
    for r in rows:
        if r["blocked"]:
            continue
        s = (json.loads(r["details"] or "{}")).get("cache") or "off"
        by_status.setdefault(s, []).append(r["latency_ms"] or 0.0)
    hits = len(by_status.get("hit", []))
    eligible = hits + len(by_status.get("stored", [])) + len(by_status.get("miss", []))
    computed = by_status.get("stored", []) + by_status.get("miss", [])
    return {
        "enabled": True, **services.cache.stats(), "days": days,
        "answered": sum(len(v) for v in by_status.values()), "hits": hits, "eligible": eligible,
        "skipped": len(by_status.get("skipped", [])),
        "hit_rate": round(hits / eligible, 3) if eligible else None,
        "median_ms_hit": _median(by_status.get("hit", [])), "median_ms_computed": _median(computed),
        "saved_seconds": round(hits * (statistics.median(computed) if computed else 0) / 1000, 1),
    }


@router.delete("", status_code=200)
def clear_cache(principal: Principal = Depends(require(Permission.MANAGE_ALL_DEPARTMENTS)),
                services: Services = Depends(get_services)) -> dict:
    if services.cache is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The answer cache is turned off")
    removed = services.db.cache_delete(everything=True)
    services.db.bump_corpus("*")
    services.db.audit("answer_cache_cleared", user_id=principal.user_id, user_email=principal.email,
                      details={"entries": removed})
    return {"removed": removed}
