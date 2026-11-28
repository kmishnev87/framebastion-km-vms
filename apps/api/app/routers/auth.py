from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from jwt import InvalidTokenError
from sqlalchemy.orm import Session

from app.core.permissions import get_permissions_for_role
from app.core.login_throttle import LoginThrottled, login_throttle
from app.core.request_client import ClientIdentityUnavailable, request_client_ip, request_is_https
from app.core.security import create_access_token, decode_access_token, exchange_for_browser_session, verify_password
from app.core.session_revocation import revoke_session
from app.core.live_cookies import live_browser_cookie
from app.core.web_session import (
    WEB_MODE_HEADER, WEB_SESSION_PATH, browser_event_watch_scope, has_web_session_proof, same_browser_origin,
    web_cookie_name, web_session_proof,
)
from app.db.session import get_db
from app.models.user import User
from app.routers.deps import get_current_user
from app.schemas.auth import LoginRequest, TokenResponse, UserMeResponse
from app.services.audit_log import create_event, request_ip, request_user_agent
from app.services.system_settings import get_system_settings_read_only

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/logout", status_code=204)
def logout(request: Request):
    authorization = request.headers.get("authorization")
    if authorization:
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token or " " in token:
            raise HTTPException(status_code=401, detail="Invalid session")
    else:
        token = request.cookies.get(web_cookie_name(), "")
        # Logout retains the browser's proof requirement, even for expired
        # credentials: a stale tab cannot clear or revoke another session.
        if token and not has_web_session_proof(request, token):
            raise HTTPException(status_code=403, detail="Browser session proof required")
    if token:
        try:
            claims = decode_access_token(token)
        except InvalidTokenError as exc:
            if isinstance(exc.__cause__, OSError):
                raise HTTPException(status_code=503, detail={"code": "session_revocation_unavailable"}) from None
            # An expired or already revoked credential can still clear local state.
        else:
            if (claims.get("web") is True) != (not authorization):
                raise HTTPException(status_code=401, detail="Invalid session")
            try:
                revoke_session(claims["sid"], claims["exp"])
            except (OSError, ValueError):
                raise HTTPException(status_code=503, detail={"code": "session_revocation_unavailable"}) from None
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    if not authorization:
        secure = request_is_https(request)
        response.delete_cookie(live_browser_cookie(), path="/api/live/", httponly=True, secure=secure, samesite="strict")
        response.delete_cookie(web_cookie_name(), path=WEB_SESSION_PATH, httponly=True, secure=secure, samesite="strict")
    return response


def _browser_response(request: Request, token: str, expires_at: str | None):
    response = JSONResponse({"web_session": web_session_proof(token), "expires_at": expires_at},
                            headers={"Cache-Control": "no-store"})
    secure = request_is_https(request)
    response.set_cookie(web_cookie_name(), token, path=WEB_SESSION_PATH, httponly=True,
                        secure=secure, samesite="strict",
                        expires=datetime.fromisoformat(expires_at) if expires_at else None)
    return response


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, request: Request, db: Session = Depends(get_db)):
    browser = request.headers.get(WEB_MODE_HEADER) == "cookie"
    if browser and not same_browser_origin(request):
        raise HTTPException(status_code=403, detail="Same-origin sign-in required")
    try:
        source_ip = request_client_ip(request, strict=True, use_tls_proxy_client=True)
    except ClientIdentityUnavailable:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Не удалось подтвердить адрес подключения. Повторите вход через несколько секунд.",
            headers={"Retry-After": "2"},
        ) from None
    try:
        attempt = login_throttle.acquire(source_ip)
    except LoginThrottled as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Слишком много попыток входа с этого адреса. Повторите немного позже.",
            headers={"Retry-After": str(exc.retry_after)},
        ) from None
    try:
        result = _authenticate_login(payload, request, db, attempt, browser=browser, source_ip=source_ip)
        if browser:
            return _browser_response(request, result.access_token, result.expires_at)
        return result
    finally:
        login_throttle.finish(attempt)


def _authenticate_login(payload, request, db, attempt, *, browser=False, source_ip=None):
    # A concurrent password/active-state update must not allow an old
    # password to mint a credential for the new generation.
    user = db.query(User).filter(User.username == payload.username).with_for_update().first()
    if user and not getattr(user, "is_active", True):
        create_event(
            db=db,
            actor=user,
            category="auth",
            event_type="auth.login_blocked_disabled",
            severity="security",
            message_ru=f"Вход пользователя {user.username} запрещён: пользователь отключён",
            message_en=f"Login for {user.username} blocked: user is disabled",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            ip_address=source_ip if source_ip is not None else request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
        )

    if not user or not verify_password(payload.password, user.password_hash):
        create_event(
            db=db,
            category="auth",
            event_type="auth.login_failed",
            severity="warning",
            message_ru=f"Неудачная попытка входа для пользователя {payload.username}",
            message_en=f"Failed login attempt for user {payload.username}",
            target_type="user",
            target_name=payload.username,
            ip_address=source_ip if source_ip is not None else request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Неверный логин или пароль",
        )

    attempt.failed = False
    expires_at = None
    if payload.stay_signed_in:
        system = get_system_settings_read_only(db)
        try:
            tz = ZoneInfo(system.timezone or "UTC")
        except Exception:
            tz = timezone.utc
        now_local = datetime.now(tz)
        expires_at = datetime.combine(now_local.date(), time.max, tzinfo=tz).replace(microsecond=0)
        expires_at = expires_at.astimezone(timezone.utc)

    token = create_access_token(user.username, expires_at=expires_at, user_id=user.id, browser=browser)
    user.last_login_at = datetime.utcnow()
    db.add(user)
    db.commit()
    create_event(
        db=db,
        actor=user,
        category="auth",
        event_type="auth.login_success",
        severity="info",
        message_ru=f"{user.username} вошёл в систему",
        message_en=f"{user.username} signed in",
        target_type="user",
        target_id=user.id,
        target_name=user.username,
        ip_address=source_ip if source_ip is not None else request_ip(request),
        user_agent=request_user_agent(request),
    )
    return TokenResponse(access_token=token, expires_at=expires_at.isoformat() if expires_at else None)


@router.post("/web-session")
def activate_browser_session(request: Request, current_user: User = Depends(get_current_user)):
    if request.headers.get(WEB_MODE_HEADER) != "cookie" or not same_browser_origin(request):
        raise HTTPException(status_code=403, detail="Same-origin sign-in required")
    raw = request.headers.get("authorization", "")
    try:
        token = exchange_for_browser_session(raw.partition(" ")[2])
    except InvalidTokenError:
        raise HTTPException(status_code=401, detail="Sign in again") from None
    # This cookie is session-only unless the old browser chose persistence.
    # Use the validated JWT expiration, never accept a later caller value.
    expiry = None
    if request.headers.get("x-kmvms-web-persistent") == "1":
        expiry = datetime.fromtimestamp(decode_access_token(token)["exp"], timezone.utc).isoformat()
    return _browser_response(request, token, expiry)


@router.get("/me", response_model=UserMeResponse)
def me(current_user: User = Depends(get_current_user), request: Request = None):
    return UserMeResponse(
        id=current_user.id,
        username=current_user.username,
        full_name=current_user.full_name,
        role=current_user.role,
        permissions=sorted(get_permissions_for_role(current_user.role)),
        is_active=bool(current_user.is_active),
        last_login_at=current_user.last_login_at.isoformat() if getattr(current_user, "last_login_at", None) else None,
        event_watch_scope=browser_event_watch_scope(request),
    )
