from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import jwt
from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.session_revocation import require_live_session
from app.core.user_sessions import user_session_generation, validate_user_session_generation
from app.core.permissions import user_has_permission
from app.models.user import User
from app.routers.deps import FORBIDDEN_DETAIL
from app.services.security_audit import audit_security_denied

MEDIA_TOKEN_TYPE = "media"
MEDIA_TOKEN_EXPIRES_SECONDS = 300


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_media_token(
    *,
    user: User,
    scope: str,
    resource: dict[str, Any],
    expires_seconds: int = MEDIA_TOKEN_EXPIRES_SECONDS,
) -> tuple[str, datetime]:
    now = _now()
    expires_at = now + timedelta(seconds=max(30, min(int(expires_seconds or MEDIA_TOKEN_EXPIRES_SECONDS), 600)))
    parent = getattr(user, "_access_session_reference", None)
    if parent is not None:
        expires_at = min(expires_at, datetime.fromtimestamp(parent[1], timezone.utc))
    generations = getattr(user, "_access_session_generations", None)
    global_generation, account_generation = generations if generations is not None else (user_session_generation(create=True), None)
    payload = {
        "typ": MEDIA_TOKEN_TYPE,
        "sub": user.username,
        "uid": getattr(user, "id", None),
        "usg": global_generation,
        "scope": scope,
        "resource": resource,
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    if account_generation is not None:
        payload["asg"] = account_generation
    if parent is not None:
        # A stream or download must not outlive the session that granted it.
        payload["sid"], payload["sxp"] = parent
    token = jwt.encode(payload, settings.jwt_secret, algorithm="HS256")
    return token, expires_at


def _invalid_token() -> HTTPException:
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid media token")


def _resource_matches(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    for key, value in expected.items():
        if str(actual.get(key)) != str(value):
            return False
    return True


def validate_media_token(
    db: Session,
    *,
    token: str | None,
    scope: str,
    resource: dict[str, Any],
    permission: str,
    request=None,
    media_area: str | None = None,
) -> User:
    if not token:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="missing",
            status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Media token required")
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], options={"require": ["exp"]})
    except jwt.ExpiredSignatureError:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="expired",
            status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Media token expired")
    except jwt.InvalidSignatureError:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="invalid_signature",
            status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise _invalid_token()
    except jwt.InvalidTokenError:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="malformed",
            status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise _invalid_token()

    if payload.get("typ") != MEDIA_TOKEN_TYPE or payload.get("scope") != scope:
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="wrong_scope",
            status_code=status.HTTP_403_FORBIDDEN,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
    if not _resource_matches(payload.get("resource") or {}, resource):
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="forbidden_target",
            status_code=status.HTTP_403_FORBIDDEN,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)

    user_id = payload.get("uid")
    # Media credentials must not move to another account reusing this name.
    user = db.query(User).filter(User.id == user_id).first() if type(user_id) is int and user_id > 0 else None
    if not user or not getattr(user, "is_active", True):
        audit_security_denied(
            db=db,
            request=request,
            event_type="security.media_token_denied",
            reason="user_not_found_or_inactive",
            status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    try:
        validate_user_session_generation(payload)
        if "sid" in payload:
            require_live_session(payload["sid"], payload.get("sxp"))
    except (ValueError, OSError):
        audit_security_denied(
            db=db, request=request, event_type="security.media_token_denied",
            reason="session_expired", status_code=status.HTTP_401_UNAUTHORIZED,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource)},
        )
        raise _invalid_token() from None
    if not user_has_permission(user.role, permission):
        audit_security_denied(
            db=db,
            actor=user,
            request=request,
            event_type="security.media_token_denied",
            reason="missing_permission",
            status_code=status.HTTP_403_FORBIDDEN,
            required_permission=permission,
            metadata={"media_area": media_area or scope, "required_scope": scope, "resource_keys": sorted(resource.keys())},
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
    return user


def media_token_response(token: str, expires_at: datetime) -> dict:
    return {
        "media_token": token,
        "token_type": "media",
        "expires_at": expires_at.isoformat().replace("+00:00", "Z"),
        "expires_in": max(0, int((expires_at - _now()).total_seconds())),
    }
