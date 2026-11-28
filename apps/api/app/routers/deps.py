from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.permissions import user_has_permission
from app.core.security import decode_access_token
from app.core.web_session import has_web_session_proof, same_browser_origin, web_cookie_name
from app.db.session import get_db
from app.models.user import User
from app.services.security_audit import audit_security_denied

bearer_scheme = HTTPBearer(auto_error=False)
FORBIDDEN_DETAIL = "Раздел недоступен. Ограничены права пользователя."
INVALID_TOKEN_DETAIL = "Недействительный токен"
USER_NOT_FOUND_DETAIL = "Пользователь не найден"


def get_current_user(
    request: Request = None,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    in_cookie = credentials is None and request is not None and not request.headers.get("authorization")
    token = request.cookies.get(web_cookie_name(), "") if in_cookie else (credentials.credentials if credentials else "")
    if not token or (in_cookie and not has_web_session_proof(request, token)):
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.unauthenticated_access_denied",
            reason="missing_authorization",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_TOKEN_DETAIL,
        )
    if in_cookie and request.method not in {"GET", "HEAD", "OPTIONS"} and not same_browser_origin(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
    try:
        payload = decode_access_token(token)
        if (payload.get("web") is True) != in_cookie:
            raise ValueError("invalid_credential_transport")
    except Exception:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.unauthenticated_access_denied",
            reason="invalid_access_token",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_TOKEN_DETAIL,
        )

    user_id = payload.get("uid")
    if type(user_id) is not int or user_id < 1:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.unauthenticated_access_denied",
            reason="missing_subject",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=INVALID_TOKEN_DETAIL,
        )

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not getattr(user, "is_active", True):
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.unauthenticated_access_denied",
            reason="user_not_found_or_inactive",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=USER_NOT_FOUND_DETAIL,
        )
    # A derivative media grant must inherit the authenticated session, never
    # acquire a newer generation if revocation happens during this request.
    user._access_session_generations = (payload["usg"], payload.get("asg"))
    user._access_session_reference = (payload["sid"], payload["exp"])
    return user


def require_auth(current_user: User = Depends(get_current_user)) -> User:
    return current_user


def require_permission(permission: str):
    def dependency(
        current_user: User = Depends(get_current_user),
        request: Request = None,
        db: Session = Depends(get_db),
    ) -> User:
        if not user_has_permission(current_user.role, permission):
            audit_security_denied(
                db=db,
                actor=current_user,
                request=request,
                event_type="security.permission_denied",
                reason="missing_permission",
                status_code=status.HTTP_403_FORBIDDEN,
                required_permission=permission,
                metadata={"actor_role": getattr(current_user, "role", None)},
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=FORBIDDEN_DETAIL,
            )
        return current_user

    return dependency


def require_permissions(*permissions: str):
    required = tuple(dict.fromkeys(str(item) for item in permissions if str(item)))
    if not required:
        raise ValueError("at_least_one_permission_required")

    def dependency(
        current_user: User = Depends(get_current_user),
        request: Request = None,
        db: Session = Depends(get_db),
    ) -> User:
        missing = [permission for permission in required if not user_has_permission(current_user.role, permission)]
        if missing:
            audit_security_denied(
                db=db,
                actor=current_user,
                request=request,
                event_type="security.permission_denied",
                reason="missing_permission",
                status_code=status.HTTP_403_FORBIDDEN,
                required_permission="+".join(required),
                metadata={"actor_role": getattr(current_user, "role", None)},
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
        return current_user

    return dependency
