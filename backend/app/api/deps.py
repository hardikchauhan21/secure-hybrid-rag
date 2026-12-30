"""FastAPI dependencies: services, authentication and authorisation."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.security.auth import AuthError
from app.security.rbac import Permission, Principal
from app.services import Services

_bearer = HTTPBearer(auto_error=False)


def get_services(request: Request) -> Services:
    return request.app.state.services


def get_principal(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    services: Services = Depends(get_services),
) -> Principal:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated",
                            headers={"WWW-Authenticate": "Bearer"})
    try:
        principal = services.auth.principal_from_token(creds.credentials)
    except AuthError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, str(exc), headers={"WWW-Authenticate": "Bearer"}) from exc
    request.state.principal = principal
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
