"""Auth, document management and admin endpoints."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile, status
from fastapi.responses import JSONResponse, RedirectResponse

from app import freshness
from app.api.deps import client_ip, get_principal, get_services, require, session_cookie_name, sso_cookie_name
from app.api.schemas import (
    DocumentDates,
    DocumentOut,
    IngestResponse,
    LoginRequest,
    LoginResponse,
    LogoutResponse,
    RestrictedTermIn,
    SessionResponse,
    Supersede,
    UserOut,
)
from app.audit_anchor import AnchorError
from app.ingestion.parsers import UnsupportedDocument
from app.ingestion.pipeline import DuplicateDocument, VersionConflict
from app.privacy import DOCUMENT_TYPES
from app.security.auth import AuthError, principal_from_user
from app.security.oidc import TRANSACTION_SECONDS, SSOError
from app.security.rbac import DEPARTMENTS, Classification, Permission, Principal, can_manage, can_read
from app.services import Services

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/api/auth", tags=["auth"])
docs_router = APIRouter(prefix="/api/documents", tags=["documents"])
admin_router = APIRouter(prefix="/api/admin", tags=["admin"])


# ------------------------------------------------------------------------ auth
@auth_router.post("/login", response_model=LoginResponse)
def login(body: LoginRequest, request: Request, response: Response,
          services: Services = Depends(get_services)) -> LoginResponse:
    if services.settings.password_login == "disabled":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Password sign-in is turned off. Use single sign-on.")
    ip = client_ip(request)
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
    if services.settings.password_login == "admins_only" and user["role"] != "admin":
        # checked after the password, so it reveals nothing about accounts to someone without one
        services.db.audit("login_denied", severity="warning", user_id=user["id"], user_email=user["email"],
                          request_id=getattr(request.state, "request_id", None),
                          details={"ip": ip, "reason": "password sign-in is limited to administrators"})
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Password sign-in is limited to administrators. Use single sign-on.")
    token = services.auth.issue_token(user)
    principal = principal_from_user(user, services.db.active_grants(user["id"]), services.settings)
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


@auth_router.post("/logout", response_model=LogoutResponse)
def logout(request: Request, response: Response, principal: Principal = Depends(get_principal),
           services: Services = Depends(get_services)) -> LogoutResponse:
    """Revokes *all* tokens of the user (token-version bump) and clears the session cookie.

    After single sign-on, ``logout_url`` ends the session at the identity provider too; otherwise the
    next "Sign in with SSO" would sign the user straight back in.
    """
    services.auth.revoke_all(principal.user_id)
    settings = services.settings
    response.delete_cookie(session_cookie_name(settings), path="/", secure=bool(settings.cookie_secure),
                           httponly=True, samesite="strict")
    claims = getattr(request.state, "session_claims", {}) or {}
    if services.sso is not None and claims.get("src") == "sso":
        return LogoutResponse(logout_url=services.sso.logout_url(claims))
    return LogoutResponse()


# ---------------------------------------------------------- single sign-on
def _sso_redirect(services: Services, error: str | None = None) -> RedirectResponse:
    """Back to the app; on failure with a fixed error code (never IdP text) for the sign-in page."""
    target = services.settings.oidc_post_login_redirect
    if error:
        target += ("&" if "?" in target else "?") + f"sso_error={error}"
    resp = RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _sso_failed(request: Request, services: Services, exc: SSOError, ip: str) -> RedirectResponse:
    services.db.audit("sso_login_failed", severity="warning",
                      request_id=getattr(request.state, "request_id", None),
                      details={"ip": ip, "code": exc.code, "reason": exc.reason[:500]})
    resp = _sso_redirect(services, exc.code)
    settings = services.settings
    resp.delete_cookie(sso_cookie_name(settings), path="/", secure=bool(settings.cookie_secure), httponly=True,
                       samesite="lax")
    return resp


def _oidc(services: Services) -> bool:
    return services.sso is not None and getattr(services.sso, "protocol", "oidc") == "oidc"


def _saml(services: Services) -> bool:
    return services.sso is not None and getattr(services.sso, "protocol", "oidc") == "saml"


def _signed_in(request: Request, services: Services, result, ip: str) -> RedirectResponse:
    """Audit the sign-in, issue the session cookie and go back to the app."""
    settings = services.settings
    user = result.user
    rid = getattr(request.state, "request_id", None)
    services.db.audit("sso_login", user_id=user["id"], user_email=user["email"], request_id=rid,
                      details={"ip": ip, "account": result.how, "groups": list(result.access.groups),
                               "protocol": getattr(services.sso, "protocol", "oidc"), **result.access.as_dict()})
    if result.previous is not None:
        services.db.audit("sso_access_changed", user_id=user["id"], user_email=user["email"], request_id=rid,
                          details={"before": result.previous, "after": result.access.as_dict()})
    token = services.auth.issue_token(user, source="sso", idp_session=result.idp_session,
                                      idp_name_format=getattr(result, "idp_name_format", None))
    resp = _sso_redirect(services)
    resp.set_cookie(session_cookie_name(settings), token.access_token, max_age=token.expires_in, path="/",
                    secure=bool(settings.cookie_secure), httponly=True, samesite="strict")
    resp.delete_cookie(sso_cookie_name(settings), path="/", secure=bool(settings.cookie_secure), httponly=True,
                       samesite="lax")
    return resp


@auth_router.get("/oidc/login", response_class=RedirectResponse, status_code=302)
def sso_login(request: Request, services: Services = Depends(get_services)) -> RedirectResponse:
    """Start single sign-on: redirect to the identity provider (a browser navigation, not an API call)."""
    if not _oidc(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Single sign-on is not configured")
    ip = client_ip(request)
    try:
        url, transaction = services.sso.begin()
    except SSOError as exc:
        return _sso_failed(request, services, exc, ip)
    settings = services.settings
    resp = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    # SameSite=Lax, not Strict: the IdP's redirect back to the callback is a cross-site navigation
    resp.set_cookie(sso_cookie_name(settings), transaction, max_age=TRANSACTION_SECONDS, path="/",
                    secure=bool(settings.cookie_secure), httponly=True, samesite="lax")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@auth_router.get("/oidc/callback", response_class=RedirectResponse, status_code=303)
def sso_callback(request: Request, services: Services = Depends(get_services)) -> RedirectResponse:
    """The identity provider sends the browser back here with an authorization code."""
    if not _oidc(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Single sign-on is not configured")
    ip = client_ip(request)
    if not request.app.state.sso_limiter.check(ip)[0]:  # each callback may call the IdP's token endpoint
        return _sso_failed(request, services, SSOError("rate_limited", "too many sign-ins from this IP"), ip)
    settings = services.settings
    params = {k: v[:4096] for k, v in request.query_params.items()
              if k in ("code", "state", "error", "error_description", "iss")}
    try:
        result = services.sso.complete(params, request.cookies.get(sso_cookie_name(settings)))
    except SSOError as exc:
        return _sso_failed(request, services, exc, ip)
    except Exception as exc:  # a bug must not leave the user on a JSON error page mid-redirect
        logger.exception("single sign-on failed")
        return _sso_failed(request, services, SSOError("failed", f"internal error: {type(exc).__name__}"), ip)
    return _signed_in(request, services, result, ip)


# ---------------------------------------------------------- SAML 2.0
@auth_router.get("/saml/login", response_class=RedirectResponse, status_code=302)
def saml_login(request: Request, services: Services = Depends(get_services)) -> RedirectResponse:
    if not _saml(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SAML single sign-on is not configured")
    url, transaction = services.sso.begin()
    settings = services.settings
    resp = RedirectResponse(url, status_code=status.HTTP_302_FOUND)
    resp.set_cookie(sso_cookie_name(settings), transaction, max_age=TRANSACTION_SECONDS, path="/",
                    secure=bool(settings.cookie_secure), httponly=True, samesite="lax")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@auth_router.post("/saml/acs", response_class=RedirectResponse, status_code=303)
async def saml_acs(request: Request, services: Services = Depends(get_services)) -> RedirectResponse:
    """The IdP's HTTP-POST. Cross-site, so this browser's SameSite cookie isn't here: the checked result waits
    under a one-time code for /saml/finish, where it is."""
    if not _saml(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SAML single sign-on is not configured")
    ip = client_ip(request)
    if not request.app.state.sso_limiter.check(ip)[0]:
        return _sso_failed(request, services, SSOError("rate_limited", "too many sign-ins from this IP"), ip)
    if int(request.headers.get("content-length") or 0) > 400_000:
        return _sso_failed(request, services, SSOError("failed", "the SAML response is too large"), ip)
    form = await request.form()
    saml_response, relay = form.get("SAMLResponse"), form.get("RelayState")
    if not isinstance(saml_response, str) or not saml_response:
        return _sso_failed(request, services, SSOError("failed", "no SAMLResponse"), ip)
    try:
        code = services.sso.accept(saml_response, relay if isinstance(relay, str) else None)
    except SSOError as exc:
        return _sso_failed(request, services, exc, ip)
    except Exception as exc:
        logger.exception("SAML sign-in failed")
        return _sso_failed(request, services, SSOError("failed", f"internal error: {type(exc).__name__}"), ip)
    resp = RedirectResponse(f"/api/auth/saml/finish?code={code}", status_code=status.HTTP_303_SEE_OTHER)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@auth_router.get("/saml/finish", response_class=RedirectResponse, status_code=303)
def saml_finish(request: Request, services: Services = Depends(get_services)) -> RedirectResponse:
    if not _saml(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SAML single sign-on is not configured")
    ip = client_ip(request)
    try:
        result = services.sso.complete_handoff(request.query_params.get("code"),
                                               request.cookies.get(sso_cookie_name(services.settings)))
    except SSOError as exc:
        return _sso_failed(request, services, exc, ip)
    except Exception as exc:
        logger.exception("SAML sign-in failed")
        return _sso_failed(request, services, SSOError("failed", f"internal error: {type(exc).__name__}"), ip)
    return _signed_in(request, services, result, ip)


@auth_router.api_route("/saml/slo", methods=["GET", "POST"], response_class=RedirectResponse, status_code=303)
async def saml_single_logout(request: Request, services: Services = Depends(get_services)) -> Response:
    """Single logout: the IdP's LogoutRequest (the person signed out elsewhere: end their sessions here and answer)
    or its LogoutResponse (to our sign-out). HTTP-Redirect (GET) or HTTP-POST."""
    if not _saml(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SAML single sign-on is not configured")
    ip = client_ip(request)
    rid = getattr(request.state, "request_id", None)
    if not request.app.state.sso_limiter.check(ip)[0]:
        return JSONResponse({"error": "too many requests"}, status_code=429)
    if request.method == "POST":
        if int(request.headers.get("content-length") or 0) > 400_000:
            return JSONResponse({"error": "the SAML message is too large"}, status_code=413)
        form = await request.form()
        fields = {k: v for k, v in form.items() if isinstance(v, str)}
        raw_query = None
    else:
        fields = {k: v for k, v in request.query_params.items()}
        raw_query = request.url.query
    relay = fields.get("RelayState")
    try:
        if fields.get("SAMLRequest"):
            outcome, reply = services.sso.idp_logout(fields["SAMLRequest"], relay, raw_query)
            user = services.db.get_user(outcome["user_id"]) if outcome["user_id"] else None
            services.db.audit("sso_single_logout", request_id=rid, user_id=user["id"] if user else None,
                              user_email=user["email"] if user else None,
                              details={"ip": ip, "scope": outcome["scope"], "sessions": outcome["sessions"],
                                       "protocol": "saml"})
            resp: Response = RedirectResponse(reply, status_code=status.HTTP_303_SEE_OTHER) if reply \
                else JSONResponse({"status": "signed out"})
            # this browser belongs to the person the IdP signed out: drop its session cookie too
            resp.delete_cookie(session_cookie_name(services.settings), path="/",
                               secure=bool(services.settings.cookie_secure), httponly=True, samesite="strict")
        elif fields.get("SAMLResponse"):
            answered = services.sso.logout_answered(fields["SAMLResponse"], raw_query)
            services.db.audit("sso_idp_logout_answered", request_id=rid, user_id=answered["user_id"],
                              details={"ip": ip, "status": answered["status"], "signed": answered["signed"]})
            resp = _sso_redirect(services)
        else:
            raise SSOError("failed", "no SAMLRequest or SAMLResponse")
    except SSOError as exc:
        services.db.audit("sso_single_logout_rejected", severity="warning", request_id=rid,
                          details={"ip": ip, "reason": exc.reason[:300], "protocol": "saml"})
        return JSONResponse({"error": exc.reason[:200]}, status_code=400)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@auth_router.get("/saml/metadata")
def saml_metadata(services: Services = Depends(get_services)) -> Response:
    """Service-provider metadata, for the IdP's "add application from metadata"."""
    if not _saml(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SAML single sign-on is not configured")
    return Response(services.sso.sp.metadata(), media_type="application/samlmetadata+xml")


@auth_router.post("/oidc/backchannel-logout")
def sso_backchannel_logout(request: Request, logout_token: str = Form("", max_length=16384),
                           services: Services = Depends(get_services)) -> JSONResponse:
    """OpenID Connect Back-Channel Logout: the IdP calls this, server to server, when a session ends there."""
    if not _oidc(services):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Single sign-on is not configured")
    ip = client_ip(request)
    headers = {"Cache-Control": "no-store"}
    if not request.app.state.sso_limiter.check(ip)[0]:
        return JSONResponse({"error": "temporarily_unavailable"}, status_code=429, headers=headers)
    rid = getattr(request.state, "request_id", None)
    try:
        if not logout_token:
            raise SSOError("failed", "no logout_token")
        outcome = services.sso.backchannel_logout(logout_token)
    except SSOError as exc:
        services.db.audit("sso_backchannel_logout_rejected", severity="warning", request_id=rid,
                          details={"ip": ip, "reason": exc.reason[:300]})
        return JSONResponse({"error": "invalid_request", "error_description": exc.reason[:200]}, status_code=400,
                            headers=headers)
    user = services.db.get_user(outcome["user_id"]) if outcome["user_id"] else None
    services.db.audit("sso_backchannel_logout", severity="info", request_id=rid,
                      user_id=user["id"] if user else None, user_email=user["email"] if user else None,
                      details={"ip": ip, "ended": outcome["scope"], "idp_session": bool(outcome["sid"])})
    return JSONResponse({}, status_code=200, headers=headers)


# ------------------------------------------------------------------- documents
def _doc_out(principal: Principal, services: Services, d: dict) -> DocumentOut:
    manage = can_manage(principal, d["department"], d["classification"])
    fields = {k: d[k] for k in DocumentOut.model_fields if k in d and k not in ("review_by", "suggested_replaces")}
    return DocumentOut(**fields, can_delete=principal.has(Permission.DELETE) and manage, can_manage=manage,
                       effective_date=freshness.iso_date(d.get("effective_at")),
                       review_by=freshness.iso_date(d.get("review_by")),
                       stale=freshness.staleness(d, services.settings.document_stale_days))


def _not_synced(services: Services, doc_id: str) -> None:
    """A synced document's content comes from its source; changing it here would drift from the source."""
    current = services.db.current_version(doc_id)
    origin = services.db.sync_source_of([current["id"]]).get(current["id"]) if current else None
    if origin:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"This document is synced from '{origin['source']}' ({origin['path']}): change it there")


def _readable_doc(principal: Principal, services: Services, doc_id: str) -> dict:
    doc = services.db.get_document(doc_id)
    # Unreadable documents are reported as missing so the endpoint is not an existence oracle.
    if doc is None or not can_read(principal, doc["department"], doc["classification"]):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return doc


def _date(value: str | None, field: str) -> float | None:
    try:
        return freshness.parse_date(value)
    except ValueError as exc:
        raise HTTPException(422, f"{field} must be a date like 2027-01-31") from exc


@docs_router.get("", response_model=list[DocumentOut])
def list_documents(principal: Principal = Depends(get_principal),
                   services: Services = Depends(get_services)) -> list[DocumentOut]:
    docs = [d for d in services.db.list_documents() if can_read(principal, d["department"], d["classification"])]
    synced = services.db.sync_source_of([d["id"] for d in docs])
    by_id = {d["id"]: d for d in docs}  # current and readable: a suggestion never names a document you can't read
    return [_doc_out(principal, services, d).model_copy(update={
        "synced_from": synced.get(d["id"]),
        "suggested_replaces": _suggestion(by_id, d)}) for d in docs]


def _suggestion(readable: dict[str, dict], d: dict) -> dict | None:
    target = readable.get(d.get("suggested_replaces") or "")
    return {k: target[k] for k in ("id", "title", "version")} if target else None


@docs_router.post("", response_model=IngestResponse, status_code=201)
def upload_document(
    request: Request,
    file: UploadFile = File(...),
    department: str = Form(...),
    classification: str = Form(...),
    title: str | None = Form(default=None, max_length=200),
    replaces: str | None = Form(default=None, max_length=64),
    change_note: str | None = Form(default=None, max_length=500),
    effective_date: str | None = Form(default=None, max_length=10),
    review_by: str | None = Form(default=None, max_length=10),
    doc_type: str | None = Form(default=None, max_length=20),
    principal: Principal = Depends(require(Permission.UPLOAD)),
    services: Services = Depends(get_services),
) -> IngestResponse:
    if department not in DEPARTMENTS:
        raise HTTPException(422, f"department must be one of {list(DEPARTMENTS)}")
    if doc_type and doc_type not in DOCUMENT_TYPES:
        raise HTTPException(422, f"doc_type must be one of {list(DOCUMENT_TYPES)}")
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
    if replaces:
        previous = _readable_doc(principal, services, replaces)
        if not can_manage(principal, previous["department"], previous["classification"]):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot replace documents at that level")
        _not_synced(services, replaces)
    effective_at, review_at = _date(effective_date, "effective_date"), _date(review_by, "review_by")
    max_bytes = services.settings.max_upload_mb * 1024 * 1024
    data = file.file.read(max_bytes + 1)  # bounded read: never buffer more than the limit
    try:
        result = services.ingestion.ingest(file.filename or "upload", data, department=department,
                                           classification=level.label, uploaded_by=principal.email, title=title,
                                           replaces=replaces or None, change_note=change_note,
                                           effective_at=effective_at, review_by=review_at, doc_type=doc_type or None)
    except (DuplicateDocument, VersionConflict) as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (UnsupportedDocument, ValueError) as exc:
        raise HTTPException(422, str(exc)) from exc
    services.db.audit("document_upload", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None), doc_ids=[result.doc_id],
                      details={"title": result.title, "department": department, "classification": level.label,
                               "chunks": result.num_chunks, "flagged_chunks": result.flagged_chunks,
                               **({"version": result.version, "replaced": result.replaced}
                                  if result.replaced else {})})
    return IngestResponse(**result.__dict__)


@docs_router.get("/{doc_id}/versions")
def document_versions(doc_id: str, principal: Principal = Depends(get_principal),
                      services: Services = Depends(get_services)) -> list[dict]:
    """Every version the caller may read, newest first, with what changed from the version before."""
    _readable_doc(principal, services, doc_id)
    versions = services.db.document_versions(doc_id)
    current = next((v for v in versions if v["status"] == "current"), None)
    readable = {v["id"] for v in versions if can_read(principal, v["department"], v["classification"])}
    by_number = {v["version"]: v for v in versions}
    out = []
    for v in versions:
        if v["id"] not in readable:
            continue
        before = by_number.get(v["version"] - 1)
        # a change summary quotes both versions: only for someone who may read both
        changes = json.loads(v["changes"]) if v.get("changes") and before and before["id"] in readable else None
        out.append({
            "id": v["id"], "version": v["version"], "status": v["status"], "title": v["title"],
            "filename": v["filename"], "classification": v["classification"], "uploaded_by": v["uploaded_by"],
            "created_at": v["created_at"], "superseded_at": v["superseded_at"], "change_note": v["change_note"],
            "changes": changes, "num_chunks": v["num_chunks"],
            "can_restore": v["status"] == "superseded"
            and can_manage(principal, v["department"], v["classification"])
            and (current is None or can_manage(principal, current["department"], current["classification"])),
        })
    return out


@docs_router.post("/{doc_id}/restore", response_model=DocumentOut)
def restore_version(doc_id: str, request: Request, principal: Principal = Depends(require(Permission.UPLOAD)),
                    services: Services = Depends(get_services)) -> DocumentOut:
    row = _readable_doc(principal, services, doc_id)
    current = next((v for v in services.db.document_versions(doc_id) if v["status"] == "current"), None)
    if not can_manage(principal, row["department"], row["classification"]) or (
            current and not can_manage(principal, current["department"], current["classification"])):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot manage this document")
    _not_synced(services, doc_id)
    try:
        restored = services.ingestion.restore(doc_id)
    except VersionConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    services.db.audit("document_restored", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None), doc_ids=[doc_id],
                      details={"title": restored["title"], "version": restored["version"],
                               "replaced": current["id"] if current else None})
    return _doc_out(principal, services, restored)


@docs_router.post("/{doc_id}/supersede", response_model=DocumentOut)
def supersede_document(doc_id: str, body: Supersede, request: Request,
                       principal: Principal = Depends(require(Permission.UPLOAD)),
                       services: Services = Depends(get_services)) -> DocumentOut:
    """Make this document the next version of ``replaces`` (typically after it said "this memo replaces …")."""
    new, old = _readable_doc(principal, services, doc_id), _readable_doc(principal, services, body.replaces)
    for d in (new, old):
        if not can_manage(principal, d["department"], d["classification"]):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot manage this document")
        _not_synced(services, d["id"])
    try:
        updated = services.ingestion.supersede(doc_id, body.replaces)
    except VersionConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    services.db.audit("document_superseded", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None), doc_ids=[doc_id, body.replaces],
                      details={"title": updated["title"], "replaced": old["title"], "version": updated["version"],
                               "suggested": new.get("suggested_replaces") == body.replaces})
    return _doc_out(principal, services, updated)


@docs_router.post("/{doc_id}/suggestion/dismiss", status_code=204)
def dismiss_suggestion(doc_id: str, request: Request, principal: Principal = Depends(require(Permission.UPLOAD)),
                       services: Services = Depends(get_services)) -> Response:
    doc = _readable_doc(principal, services, doc_id)
    if not can_manage(principal, doc["department"], doc["classification"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot manage this document")
    if doc.get("suggested_replaces"):
        services.db.set_suggested_replaces(doc_id, None)
        services.db.audit("replacement_suggestion_dismissed", user_id=principal.user_id,
                          user_email=principal.email, request_id=getattr(request.state, "request_id", None),
                          doc_ids=[doc_id, doc["suggested_replaces"]], details={"title": doc["title"]})
    return Response(status_code=204)


@docs_router.patch("/{doc_id}", response_model=DocumentOut)
def set_document_dates(doc_id: str, body: DocumentDates, request: Request,
                       principal: Principal = Depends(require(Permission.UPLOAD)),
                       services: Services = Depends(get_services)) -> DocumentOut:
    """Set or clear the date on the document and its review date; set its type (for retention rules)."""
    doc = _readable_doc(principal, services, doc_id)
    if not can_manage(principal, doc["department"], doc["classification"]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot manage this document")
    fields = {}
    if "effective_date" in body.model_fields_set:
        fields["effective_at"] = _date(body.effective_date, "effective_date")
    if "review_by" in body.model_fields_set:
        fields["review_by"] = _date(body.review_by, "review_by")
    if body.doc_type is not None:
        if body.doc_type not in DOCUMENT_TYPES:
            raise HTTPException(422, f"doc_type must be one of {list(DOCUMENT_TYPES)}")
        fields["doc_type"] = body.doc_type
    if not fields:
        raise HTTPException(422, "Nothing to change")
    services.db.update_document_dates(doc_id, **fields)
    services.db.audit("document_dates", user_id=principal.user_id, user_email=principal.email,
                      request_id=getattr(request.state, "request_id", None), doc_ids=[doc_id],
                      details={k: v if k == "doc_type" else freshness.iso_date(v) for k, v in fields.items()})
    return _doc_out(principal, services, services.db.get_document(doc_id))


@docs_router.delete("/{doc_id}", status_code=204)
def delete_document(doc_id: str, principal: Principal = Depends(require(Permission.DELETE)),
                    services: Services = Depends(get_services)) -> None:
    doc = _readable_doc(principal, services, doc_id)
    versions = services.db.document_versions(doc_id)
    # deleting removes every version, so the caller must be allowed to manage each of them
    if not all(can_manage(principal, v["department"], v["classification"]) for v in versions or [doc]):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You cannot delete documents in this department")
    _not_synced(services, doc_id)
    services.ingestion.delete(doc_id)
    services.db.audit("document_delete", user_id=principal.user_id, user_email=principal.email,
                      doc_ids=[v["id"] for v in versions] or [doc_id],
                      details={"title": doc["title"], "versions": len(versions) or 1})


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


@admin_router.get("/audit/anchors")
def verify_anchors(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
                   services: Services = Depends(get_services)) -> dict:
    """Compare the write-once anchors with the audit log: detects a rewritten (even re-forged) chain."""
    if services.anchors is None:
        return {"configured": False}
    try:
        return {"configured": True, "bucket": services.anchors.bucket} | services.anchors.verify()
    except AnchorError as exc:
        raise HTTPException(502, str(exc)) from exc


@admin_router.post("/audit/anchors")
def write_anchor(principal: Principal = Depends(require(Permission.VIEW_AUDIT)),
                 services: Services = Depends(get_services)) -> dict:
    """Write an anchor now (normally hourly)."""
    if services.anchors is None:
        raise HTTPException(409, "Audit anchors are not configured (AUDIT_ANCHOR_BUCKET)")
    try:
        written = services.anchors.publish()
    except AnchorError as exc:
        raise HTTPException(502, str(exc)) from exc
    if written:
        services.db.audit(user_id=principal.user_id, user_email=principal.email, event_type="audit_anchor_written",
                          details={"through_id": written["through_id"], "key": written["key"]})
    return {"written": written}


@admin_router.get("/stats")
def stats(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
          services: Services = Depends(get_services)) -> dict:
    return services.db.audit_stats() | {"indexed_chunks": services.store.count(),
                                        "documents": len(services.db.list_documents())}


@admin_router.get("/users")
def users(_: Principal = Depends(require(Permission.VIEW_AUDIT)),
          services: Services = Depends(get_services)) -> list[dict]:
    sso = services.db.identities_by_user()
    return [principal_from_user(u, services.db.active_grants(u["id"]), services.settings).to_dict() | {
        "is_active": u["is_active"],
        "sso": u["id"] in sso,
        "sso_groups": sso.get(u["id"], {}).get("groups", []),
        "last_sso_login": sso.get(u["id"], {}).get("last_login_at"),
    } for u in services.db.list_users()]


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
