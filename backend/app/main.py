"""FastAPI application factory.

Run locally:  uvicorn app.main:app --reload
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app import __version__
from app.api.ratelimit import build_rate_limiter
from app.api.routes_access import router as access_router
from app.api.routes_analytics import router as analytics_router
from app.api.routes_cache import router as cache_router
from app.api.routes_chat import router as chat_router
from app.api.routes_feedback import router as feedback_router
from app.api.routes_other import admin_router, auth_router, docs_router
from app.api.routes_privacy import me_router as privacy_me_router
from app.api.routes_privacy import router as privacy_router
from app.api.routes_scim import router as scim_router
from app.api.routes_sync import router as sync_router
from app.config import Settings, get_settings
from app.observability.logging import configure_logging, request_id_var
from app.observability.metrics import HTTP_LATENCY, HTTP_REQUESTS, INDEXED_CHUNKS, REGISTRY
from app.services import Services, build_services

logger = logging.getLogger(__name__)
SYNC_CHECK_SECONDS = 30


def _retention_due(services: Services) -> dict | None:
    """Apply the retention policy once a day; one replica at a time."""
    from app import privacy

    if not privacy.retention_due(services.db) or not services.db.try_lease("retention", 30 * 60):
        return None
    try:
        return privacy.run_retention(services)
    finally:
        services.db.release_lease("retention")


def _anchor_due(services: Services) -> dict | None:
    """Write the audit chain head to write-once storage when it is due; one server at a time."""
    anchors = services.anchors
    if anchors is None or not anchors.due(services.settings.audit_anchor_interval_minutes):
        return None
    if not services.db.try_lease("audit-anchor", 300):
        return None
    try:
        written = anchors.publish()
    finally:
        services.db.release_lease("audit-anchor")
    if written:
        services.db.audit(event_type="audit_anchor_written", details={"through_id": written["through_id"],
                                                                     "key": written["key"]})
    return written


async def _maintenance(services: Services) -> None:
    """Background jobs: due document-sync sources, the daily retention run and expired cached answers.

    In a worker thread: they block."""
    from app.sync import run_due

    while True:
        await asyncio.sleep(SYNC_CHECK_SECONDS)
        if services.settings.sync_scheduler:
            try:
                for result in await asyncio.to_thread(run_due, services):
                    logger.info("synced %s: %s %s", result["source"], result["status"], result["counts"])
            except Exception:  # keep the loop alive; each run records its own failure
                logger.exception("document sync scheduler failed")
        if services.settings.retention_scheduler:
            try:
                result = await asyncio.to_thread(_retention_due, services)
                if result:
                    logger.info("retention run: %s", result["counts"])
            except Exception:
                logger.exception("retention run failed")
        if services.anchors is not None:
            try:
                await asyncio.to_thread(_anchor_due, services)
            except Exception:
                logger.exception("audit anchor failed")
        if services.cache is not None:
            try:  # expired entries hold questions people asked: don't keep them past their time
                await asyncio.to_thread(services.cache.purge)
            except Exception:
                logger.exception("answer cache purge failed")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Cross-Origin-Opener-Policy": "same-origin",
}


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level, json_logs=settings.app_env != "test")
    if settings.langsmith_tracing:
        # LangGraph/LangChain pick these up automatically; LANGSMITH_API_KEY comes from the environment.
        os.environ.setdefault("LANGSMITH_TRACING", "true")
        os.environ.setdefault("LANGSMITH_PROJECT", "enterprise-rag-copilot")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        svc = services or build_services(settings)
        app.state.services = svc
        if settings.seed_sample_corpus and svc.store.count() == 0:
            from scripts.generate_sample_corpus import DEFAULT_OUT, generate
            from scripts.ingest_corpus import ingest_manifest

            with svc.db.exclusive("sample-corpus"):  # one replica ingests; the others then find it indexed
                if svc.store.count() == 0:
                    if not (DEFAULT_OUT / "manifest.json").exists():
                        generate(DEFAULT_OUT)
                    logger.info("seeded sample corpus: %s", ingest_manifest(svc, DEFAULT_OUT))
        INDEXED_CHUNKS.set(svc.store.count())
        scheduler = (asyncio.create_task(_maintenance(svc))
                     if settings.sync_scheduler or settings.retention_scheduler or svc.cache or svc.anchors
                     else None)
        yield
        if scheduler:
            scheduler.cancel()

    app = FastAPI(
        title=settings.app_name,
        version=__version__,
        description="Agentic RAG over internal documents with RBAC, guardrails, audit logging and evaluation.",
        lifespan=lifespan,
        docs_url="/docs" if settings.app_env != "production" else None,
        redoc_url=None,
    )
    redis_client = None
    if settings.redis_url:
        import redis

        redis_client = redis.Redis.from_url(settings.redis_url, socket_timeout=0.5, socket_connect_timeout=0.5)
    app.state.redis = redis_client
    app.state.chat_limiter = build_rate_limiter(settings.redis_url, settings.rate_limit_per_minute, 60,
                                                "rl:chat", client=redis_client)
    # login: per source IP (spraying) and per account (credential stuffing from many IPs)
    app.state.login_limiter = build_rate_limiter(settings.redis_url, settings.login_rate_limit_per_minute, 60,
                                                 "rl:login-ip", client=redis_client)
    app.state.account_limiter = build_rate_limiter(settings.redis_url, settings.login_rate_limit_per_account, 300,
                                                   "rl:login-acct", client=redis_client)
    app.state.sso_limiter = build_rate_limiter(settings.redis_url, settings.sso_rate_limit_per_minute, 60,
                                               "rl:sso-ip", client=redis_client)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID", "X-CSRF-Token"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if incoming.isalnum() and len(incoming) <= 64 else uuid.uuid4().hex
        request.state.request_id = rid
        token = request_id_var.set(rid)
        started = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("unhandled error")
            response = JSONResponse({"detail": "Internal server error", "request_id": rid}, status_code=500)
        finally:
            request_id_var.reset(token)
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")  # templated path → bounded metric cardinality
        HTTP_REQUESTS.labels(request.method, path, str(response.status_code)).inc()
        HTTP_LATENCY.labels(request.method, path).observe(time.perf_counter() - started)
        response.headers["X-Request-ID"] = rid
        for k, v in SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        return response

    app.include_router(auth_router)
    app.include_router(chat_router)
    app.include_router(docs_router)
    app.include_router(admin_router)
    app.include_router(feedback_router)
    app.include_router(access_router)
    app.include_router(analytics_router)
    app.include_router(sync_router)
    app.include_router(privacy_router)
    app.include_router(privacy_me_router)
    app.include_router(cache_router)
    app.include_router(scim_router)

    @app.get("/health", tags=["ops"])
    def health() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/ready", tags=["ops"])
    def ready(request: Request) -> JSONResponse:
        svc: Services = request.app.state.services
        try:
            chunks = svc.store.count()
            svc.db.list_restricted_terms()
        except Exception as exc:  # pragma: no cover - infra failure path
            return JSONResponse({"status": "unavailable", "error": type(exc).__name__}, status_code=503)
        INDEXED_CHUNKS.set(chunks)
        body: dict = {"status": "ready", "indexed_chunks": chunks}
        if request.app.state.redis is not None:
            # limits degrade to per-process when Redis is down, so report it without failing readiness
            try:
                body["rate_limit_backend"] = "redis" if request.app.state.redis.ping() else "memory-fallback"
            except Exception:
                body["rate_limit_backend"] = "memory-fallback"
        else:
            body["rate_limit_backend"] = "memory"
        return JSONResponse(body)

    @app.get("/metrics", tags=["ops"], include_in_schema=False)
    def metrics() -> Response:
        return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)

    @app.get("/api/config", tags=["ops"])
    def public_config(request: Request) -> dict:
        svc: Services = request.app.state.services
        return {
            "llm": svc.llm.name if svc.llm else "offline-extractive",
            "embedder": svc.store.embedder.name,
            "web_search": svc.web_search_name,
            "vector_store": "qdrant" + (" (server)" if settings.qdrant_url else " (embedded)"),
            "version": __version__,
            "access_requests": settings.access_requests,
            "auth": {
                "password_login": settings.password_login,
                "sso": {"provider": settings.oidc_provider_name,
                        "login_url": f"/api/auth/{getattr(svc.sso, 'protocol', 'oidc')}/login"}
                if svc.sso is not None else None,
            },
        }

    return app


app = create_app()
