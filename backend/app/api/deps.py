"""FastAPI dependencies: services, authentication and authorisation."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.security.auth import AuthError
from app.security.rbac import Permission, Principal
from app.services import Services

_bearer = HTTPBearer(auto_error=False)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
CSRF_HEADER = "X-CSRF-Token"


def session_cookie_name(settings) -> str:
    # __Host- prefix: browser enforces Secure, Path=/ and no Domain (no subdomain can set or read it)
    return "__Host-copilot_session" if settings.cookie_secure else "copilot_session"


def sso_cookie_name(settings) -> str:
    """The sign-in transaction cookie (state, nonce, PKCE verifier) while the user is at the IdP."""
    return "__Host-copilot_sso" if settings.cookie_secure else "copilot_sso"


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    services: Services = Depends(get_services),
) -> Principal:
    if creds is not None and creds.scheme.lower() == "bearer":
        token = creds.credentials  # API clients: a header is never sent automatically -> no CSRF risk
    else:
        token = request.cookies.get(session_cookie_name(services.settings))
        if not token:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated",
                                headers={"WWW-Authenticate": "Bearer"})
        # Browsers attach cookies automatically, so state-changing requests must prove same-origin intent.
        if request.method not in _SAFE_METHODS and not services.auth.verify_csrf(
            token, request.headers.get(CSRF_HEADER, "")
        ):
            services.db.audit("csrf_rejected", severity="warning",
                              request_id=getattr(request.state, "request_id", None),
                              details={"path": request.url.path, "method": request.method})
            raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF token missing or invalid")
    try:
        principal, claims = services.auth.verify(token)
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    request.state.principal = principal
    request.state.session_claims = claims
    return principal


def require(permission: Permission) -> Callable[..., Principal]:
    def _dep(request: Request, principal: Principal = Depends(get_principal),
             services: Services = Depends(get_services)) -> Principal:
        if not principal.has(permission):
            services.db.audit("authorization_denied", severity="warning", user_id=principal.user_id,
                              user_email=principal.email, request_id=getattr(request.state, "request_id", None),
                              details={"permission": permission.value, "path": request.url.path})
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing permission: {permission.value}")
        return principal

    return _dep
