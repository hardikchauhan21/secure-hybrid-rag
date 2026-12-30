"""Auth, document management and admin endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status

from app.api.deps import get_principal, get_services, require, session_cookie_name
from app.api.schemas import (
    DocumentOut,
    IngestResponse,
    LoginRequest,
    LoginResponse,
    RestrictedTermIn,
    SessionResponse,
    UserOut,
)
from app.ingestion.parsers import UnsupportedDocument
from app.ingestion.pipeline import DuplicateDocument
from app.security.auth import AuthError, principal_from_user
from app.security.rbac import DEPARTMENTS, Classification, Permission, Principal, can_manage, can_read
from app.services import Services

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])
docs_router = APIRouter(prefix="/api/documents", tags=["documents"])
admin_router = APIRouter(prefix="/api/admin", tags=["admin"])


# ------------------------------------------------------------------------ auth
@auth_router.post("/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, response: Response,
          services: Services = Depends(get_services)) -> LoginResponse:
    ip = request.client.host if request.client else "unknown"
    allowed, retry = request.app.state.login_limiter.check(ip)
    if allowed:
        allowed, retry = request.app.state.account_limiter.check(body.email.lower()[:254])
    if not allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many login attempts",
                            headers={"Retry-After": str(int(retry) + 1)})
    try:
        user = services.auth.authenticate(body.email, body.password)
    except AuthError as exc:
        services.db.audit("login_failed", severity="warning", user_email=body.email.lower()[:254],
                          request_id=getattr(request.state, "request_id", None), details={"ip": ip})
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc)) from exc
    token = services.auth.issue_token(user)
    principal = principal_from_user(user)
    services.db.audit("login", user_id=user["id"], user_email=user["email"],
                      request_id=getattr(request.state, "request_id", None), details={"ip": ip})
    user_out = UserOut(**principal.to_dict())
    if body.session == "cookie":
        settings = services.settings
        response.set_cookie(session_cookie_name(settings), token.access_token, max_age=token.expires_in,
                            path="/", secure=bool(settings.cookie_secure), httponly=True, samesite="strict")
        response.headers["Cache-Control"] = "no-store"
        return LoginResponse(csrf_token=services.auth.csrf_token(token.access_token),
                             expires_in=token.expires_in, user=user_out)
    return LoginResponse(access_token=token.access_token, expires_in=token.expires_in, user=user_out)


@auth_router.get("/me", response_model=UserOut)
def me(principal: Principal = Depends(get_principal)) -> UserOut:
    return UserOut(**principal.to_dict())


@auth_router.get("/session", response_model=SessionResponse)
def session(response: Response, request: Request, services: Services = Depends(get_services)) -> SessionResponse:
    """Restore a cookie session after a page reload: the user and the session's CSRF token.

    Safe as a GET: the CSRF token is derived from the httpOnly cookie, and a cross-site page
    cannot read this response (no CORS credentials, SameSite=Strict cookie).
    """
    response.headers["Cache-Control"] = "no-store"
    token = request.cookies.get(session_cookie_name(services.settings))
    if not token:
        return SessionResponse(authenticated=False)
    try:
        principal = services.auth.principal_from_token(token)
    except AuthError:
        return SessionResponse(authenticated=False)
    return SessionResponse(authenticated=True, user=UserOut(**principal.to_dict()),
                           csrf_token=services.auth.csrf_token(token))


@auth_router.post("/logout", status_code=204)
def logout(response: Response, principal: Principal = Depends(get_principal),
           services: Services = Depends(get_services)) -> None:
    """Revokes *all* tokens of the user (token-version bump) and clears the session cookie."""
    services.auth.revoke_all(principal.user_id)
    settings = services.settings
    response.delete_cookie(session_cookie_name(settings), path="/", secure=bool(settings.cookie_secure),
                           httponly=True, samesite="strict")


# ------------------------------------------------------------------- documents
@docs_router.get("", response_model=list[DocumentOut])
def list_documents(principal: Principal = Depends(get_principal),
                   services: Services = Depends(get_services)) -> list[DocumentOut]:
    out = []
    for d in services.db.list_documents():
        if can_read(principal, d["department"], d["classification"]):
            out.append(DocumentOut(**{k: d[k] for k in DocumentOut.model_fields if k in d},
                                   can_delete=principal.has(Permission.DELETE)
                                   and can_manage(principal, d["department"], d["classification"])))
    return out


@docs_router.post("", response_model=IngestResponse, status_code=201)
def upload_document(
    request: Request,
    file: UploadFile = File(...),
    department: str = Form(...),
    classification: str = Form(...),
    title: str | None = Form(default=None, max_length=200),
    principal: Principal = Depends(require(Permission.UPLOAD)),
    services: Services = Depends(get_services),
) -> IngestResponse:
    if department not in DEPARTMENTS:
        raise HTTPException(422, f"department must be one of {list(DEPARTMENTS)}")
    try:
        level = Classification.parse(classification)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not can_manage(principal, department, level):
        services.db.audit("authorization_denied", severity="warning", user_id=principal.user_id,
                          user_email=principal.email, details={"action": "upload", "department": department,
                                                               "classification": level.label})
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "You can only upload to your own departments, at or below your clearance")
    max_bytes = services.settings.max_upload_mb * 1024 * 1024
    data = file.file.read(max_bytes + 1)  # bounded read: never buffer more than the limit
    try:
        result = services.ingestion.ingest(file.filename or "upload", data, department=department,
                                           classification=level.label, uploaded_by=principal.email, title=title)
    except DuplicateDocument as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (UnsupportedDocument, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    services.db.audit("document_upload", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None), doc_ids=[result.doc_id],
                      details={"title": result.title, "department": department, "classification": level.label,
                               "chunks": result.num_chunks, "flagged_chunks": result.flagged_chunks})
    return IngestResponse(**result.__dict__)


@docs_router.delete("/{doc_id}", status_code=204)
def delete_document(doc_id: str, principal: Principal = Depends(require(Permission.DELETE)),
                    services: Services = Depends(get_services)) -> None:
    doc = services.db.get_document(doc_id)
    # Unreadable documents are reported as missing so the endpoint is not an existence oracle.
    if doc is None or not can_read(principal, doc["department"], doc["classification"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    if not can_manage(principal, doc["department"], doc["classification"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot delete documents in this department")
    services.ingestion.delete(doc_id)
    services.db.audit("document_delete", user_id=principal.user_id, user_email=principal.email,
                      doc_ids=[doc_id], details={"title": doc["title"]})


# ----------------------------------------------------------------------- admin
@admin_router.get("/audit")
def audit_log(limit: int = 100, offset: int = 0, event_type: str | None = None, blocked: bool | None = None,
              _: Principal = Depends(require(Permission.VIEW_AUDIT)),
              services: Services = Depends(get_services)) -> list[dict]:
    return services.db.list_audit(limit=max(1, min(limit, 500)), offset=max(0, offset),
                                  event_type=event_type, blocked=blocked)


@admin_router.get("/audit/verify")
def verify_audit(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
                 services: Services = Depends(get_services)) -> dict:
    """Recompute the audit hash chain: detects edited, deleted or re-ordered audit rows."""
    return services.db.verify_audit_chain()


@admin_router.get("/stats")
def stats(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
          services: Services = Depends(get_services)) -> dict:
    return services.db.audit_stats() | {"indexed_chunks": services.store.count(),
                                        "documents": len(services.db.list_documents())}


@admin_router.get("/users")
def users(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
          services: Services = Depends(get_services)) -> list[dict]:
    return [principal_from_user(u).to_dict() | {"is_active": u["is_active"]} for u in services.db.list_users()]


@admin_router.get("/restricted-terms")
def restricted_terms(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
                     services: Services = Depends(get_services)) -> list[dict]:
    return services.db.list_restricted_terms()


@admin_router.post("/restricted-terms", status_code=201)
def add_restricted_term(body: RestrictedTermIn, principal: Principal = Depends(require(Permission.VIEW_AUDIT)),
                        services: Services = Depends(get_services)) -> dict:
    if body.department not in DEPARTMENTS:
        raise HTTPException(422, f"department must be one of {list(DEPARTMENTS)}")
    services.db.add_restricted_term(body.term, body.department, body.classification)
    services.db.audit("restricted_term_added", user_id=principal.user_id, user_email=principal.email,
                      details=body.model_dump())
    return body.model_dump()
