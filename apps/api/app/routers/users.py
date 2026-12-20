from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from app.core.permissions import (
    PERMISSION_MANAGE_SETTINGS,
    PERMISSION_VIEW_LIVE,
    PERMISSION_VIEW_TIMELINE,
    ROLE_ADMIN,
    ROLE_OPERATOR,
    ROLE_OWNER,
    ROLE_VIEWER,
    get_permissions_for_role,
    user_has_permission,
)
from app.core.security import hash_password, verify_password
from app.core.user_sessions import account_session_generation
from app.db.session import get_db
from app.models.camera import Camera
from app.models.user import User
from app.models.workspace_layout import UserWorkspaceLayout
from app.routers.deps import FORBIDDEN_DETAIL, get_current_user, require_permission
from app.schemas.user import ROLES, UserCreateRequest, UserResponse, UserUpdateRequest
from app.services.audit_log import create_event, request_ip, request_user_agent

router = APIRouter(prefix="/users", tags=["users"])

WORKSPACE_LAYOUT_VERSION = 1
WORKSPACE_LAYOUT_MAX_TILES = 64
WORKSPACE_DISPLAY_MAX_TILES = 16
WORKSPACE_LAYOUT_MODES = ("manual", "grid", "grid-2", "grid-3", "frames")
WORKSPACE_LAYOUT_MAX_SIDEBAR_CAMERAS = 512
WORKSPACE_PERMISSIONS = {
    "live": PERMISSION_VIEW_LIVE,
    "chronology": PERMISSION_VIEW_TIMELINE,
}
WORKSPACE_STREAMS = {"main", "sub", "sub2"}


def commit_user_change(db: Session) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if "username" in str(exc.orig).lower():
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="Пользователь с таким логином уже существует") from None
        raise


def revoke_account_sessions(db: Session, user_id: int) -> None:
    # Both login and credential changes lock this account. Publish revocation
    # before commit: if commit fails, re-login may be needed but a successfully
    # changed password must never leave an old credential valid.
    try:
        account_session_generation(user_id, rotate=True)
        from app.services.mobile_push_store import revoke
        revoke(db, user_id)
    except (OSError, ValueError):
        db.rollback()
        raise HTTPException(status_code=503, detail="Не удалось отозвать старые сеансы. Настройки не сохранены.") from None


def serialize_user(user: User) -> UserResponse:
    return UserResponse(
        id=user.id,
        username=user.username,
        display_name=user.full_name or "",
        role=user.role,
        is_active=bool(user.is_active),
        created_at=user.created_at,
        updated_at=user.updated_at,
        last_login_at=getattr(user, "last_login_at", None),
    )


def validate_role(role: str) -> str:
    value = str(role or "").strip().lower()
    if value not in ROLES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Недопустимая роль")
    return value


def validate_workspace_access(workspace_key: str, current_user: User) -> str:
    key = str(workspace_key or "").strip().lower()
    required_permission = WORKSPACE_PERMISSIONS.get(key)
    if not required_permission:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Workspace not found")
    if not user_has_permission(getattr(current_user, "role", ""), required_permission):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
    return key


def _safe_float(value, *, default: float, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _safe_int(value, *, default: int, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def accessible_workspace_camera_ids(db: Session) -> set[str]:
    rows = db.query(Camera.id).filter(Camera.deleted_at.is_(None)).all()
    return {str(row[0]) for row in rows}


def sanitize_sidebar_camera_order(raw_order, accessible_camera_ids: set[str] | None = None) -> list[str]:
    if raw_order is None:
        return []
    if not isinstance(raw_order, list):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Sidebar camera order must be a list")

    allowed = {str(value) for value in accessible_camera_ids} if accessible_camera_ids is not None else None
    result: list[str] = []
    seen: set[str] = set()
    for raw_id in raw_order[:WORKSPACE_LAYOUT_MAX_SIDEBAR_CAMERAS]:
        if isinstance(raw_id, (dict, list, tuple, set)):
            continue
        camera_id = str(raw_id or "").strip()[:64]
        if not camera_id or camera_id in seen:
            continue
        if allowed is not None and camera_id not in allowed:
            continue
        seen.add(camera_id)
        result.append(camera_id)
    return result


def _frame_priority_camera_id(value, accessible_camera_ids: set[str] | None) -> str | None:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    camera_id = str(value).strip()
    if not camera_id or len(camera_id) > 64:
        return None
    if accessible_camera_ids is not None and camera_id not in accessible_camera_ids:
        return None
    return camera_id


def sanitize_workspace_layout(workspace_key: str, payload: dict, accessible_camera_ids: set[str] | None = None) -> dict:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Layout payload must be an object")

    layout_version = _safe_int(
        payload.get("layout_version", payload.get("layoutVersion", WORKSPACE_LAYOUT_VERSION)),
        default=WORKSPACE_LAYOUT_VERSION,
        minimum=WORKSPACE_LAYOUT_VERSION,
        maximum=WORKSPACE_LAYOUT_VERSION,
    )
    if layout_version != WORKSPACE_LAYOUT_VERSION:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported workspace layout version")

    raw_tiles = payload.get("tiles", [])
    if raw_tiles is None:
        raw_tiles = []
    if not isinstance(raw_tiles, list):
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Layout tiles must be a list")
    if len(raw_tiles) > WORKSPACE_LAYOUT_MAX_TILES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Too many workspace tiles")

    tiles = []
    seen_camera_ids: set[str] = set()
    for index, raw_tile in enumerate(raw_tiles):
        if not isinstance(raw_tile, dict):
            continue
        camera_id = str(raw_tile.get("cameraId") or raw_tile.get("camera_id") or "").strip()[:64]
        if not camera_id or camera_id in seen_camera_ids:
            continue
        seen_camera_ids.add(camera_id)

        w_pct = _safe_float(raw_tile.get("wPct"), default=0.25, minimum=0.05, maximum=1.0)
        h_pct = _safe_float(raw_tile.get("hPct"), default=0.25, minimum=0.05, maximum=1.0)
        x_pct = _safe_float(raw_tile.get("xPct"), default=0.0, minimum=0.0, maximum=1.0 - w_pct)
        y_pct = _safe_float(raw_tile.get("yPct"), default=0.0, minimum=0.0, maximum=1.0 - h_pct)
        tile = {
            "id": str(raw_tile.get("id") or f"{workspace_key}-{camera_id}-{index}")[:128],
            "cameraId": camera_id,
            "xPct": x_pct,
            "yPct": y_pct,
            "wPct": w_pct,
            "hPct": h_pct,
            "z": _safe_int(raw_tile.get("z"), default=index + 2, minimum=1, maximum=10000),
        }
        if workspace_key == "live":
            stream = str(raw_tile.get("stream") or "main").strip().lower()
            tile["stream"] = stream if stream in WORKSPACE_STREAMS else "main"
        tiles.append(tile)

    result = {
        "layout_version": WORKSPACE_LAYOUT_VERSION,
        "tiles": tiles,
        "sidebarCameraOrder": sanitize_sidebar_camera_order(payload.get("sidebarCameraOrder"), accessible_camera_ids),
    }
    priority = _frame_priority_camera_id(payload.get("framePriorityCameraId"), accessible_camera_ids)
    if priority:
        result["framePriorityCameraId"] = priority
    mode = payload.get("layoutMode")
    if isinstance(mode, str) and mode in WORKSPACE_LAYOUT_MODES:
        result["layoutMode"] = mode
    return result


def active_owner_count(db: Session, exclude_user_id: int | None = None) -> int:
    query = db.query(User).filter(User.role == ROLE_OWNER, User.is_active == True)  # noqa: E712
    if exclude_user_id is not None:
        query = query.filter(User.id != exclude_user_id)
    return query.count()


def active_critical_user_count(db: Session, exclude_user_id: int | None = None) -> int:
    query = db.query(User).filter(
        User.role.in_([ROLE_OWNER, ROLE_ADMIN]),
        User.is_active == True,  # noqa: E712
    )
    if exclude_user_id is not None:
        query = query.filter(User.id != exclude_user_id)
    return query.count()


def ensure_not_last_active_owner(db: Session, user: User, next_role: str | None = None, next_active: bool | None = None):
    role_after = next_role if next_role is not None else user.role
    active_after = bool(next_active) if next_active is not None else bool(user.is_active)
    if user.role == ROLE_OWNER and bool(user.is_active) and (role_after != ROLE_OWNER or not active_after):
        if active_owner_count(db, exclude_user_id=user.id) <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Нельзя отключить или понизить последнего активного владельца",
            )


def ensure_can_create_role(current_user: User, role: str) -> None:
    if current_user.role == ROLE_OWNER and role in {ROLE_ADMIN, ROLE_OPERATOR, ROLE_VIEWER}:
        return
    if current_user.role == ROLE_ADMIN and role in {ROLE_OPERATOR, ROLE_VIEWER}:
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)


def ensure_can_modify_user(
    current_user: User,
    target: User,
    next_role: str | None = None,
    next_active: bool | None = None,
) -> None:
    if current_user.id == target.id:
        if next_role is not None and next_role != target.role:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя изменить собственную роль")
        if next_active is False and bool(target.is_active):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя отключить собственную учетную запись")

    if target.role == ROLE_OWNER:
        if current_user.id != target.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
        if next_role is not None and next_role != ROLE_OWNER:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Владельца нельзя понизить")
        if next_active is False and bool(target.is_active):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Владельца нельзя отключить")

    if current_user.role == ROLE_OWNER:
        return

    if current_user.role == ROLE_ADMIN:
        if target.role in {ROLE_OWNER, ROLE_ADMIN} and target.id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
        if next_role in {ROLE_OWNER, ROLE_ADMIN} and target.id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
        return

    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)


@router.get("/me")
def users_me(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "username": current_user.username,
        "display_name": current_user.full_name or "",
        "role": current_user.role,
        "is_active": bool(current_user.is_active),
        "permissions": sorted(get_permissions_for_role(current_user.role)),
        "last_login_at": getattr(current_user, "last_login_at", None),
    }


@router.get("/me/workspaces/{workspace_key}/layout")
def get_workspace_layout(
    workspace_key: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    key = validate_workspace_access(workspace_key, current_user)
    row = (
        db.query(UserWorkspaceLayout)
        .filter(UserWorkspaceLayout.user_id == current_user.id, UserWorkspaceLayout.workspace_key == key)
        .first()
    )
    layout = sanitize_workspace_layout(key, row.layout if row else {}, accessible_workspace_camera_ids(db))
    # A legacy workspace may hold more cameras. Cap the displayed selection
    # without rewriting the saved row just because the user opened it.
    layout["tiles"] = layout["tiles"][:WORKSPACE_DISPLAY_MAX_TILES]
    return {
        "workspace_key": key,
        **layout,
        "updated_at": row.updated_at if row else None,
        "warnings": [],
    }


@router.put("/me/workspaces/{workspace_key}/layout")
def put_workspace_layout(
    workspace_key: str,
    payload: dict,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    key = validate_workspace_access(workspace_key, current_user)
    camera_ids = accessible_workspace_camera_ids(db)
    layout = sanitize_workspace_layout(key, payload, camera_ids)
    if len(layout["tiles"]) > WORKSPACE_DISPLAY_MAX_TILES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Maximum 16 cameras per workspace")
    row = (
        db.query(UserWorkspaceLayout)
        .filter(UserWorkspaceLayout.user_id == current_user.id, UserWorkspaceLayout.workspace_key == key)
        .first()
    )
    if row is None:
        row = UserWorkspaceLayout(
            user_id=current_user.id,
            workspace_key=key,
            layout_version=WORKSPACE_LAYOUT_VERSION,
            layout=layout,
        )
    else:
        # Older or already open tabs do not send this preference. An explicit
        # null clears it; an omitted property must not erase it.
        if "framePriorityCameraId" not in payload and isinstance(row.layout, dict):
            priority = _frame_priority_camera_id(row.layout.get("framePriorityCameraId"), camera_ids)
            if priority:
                layout["framePriorityCameraId"] = priority
        if "layoutMode" not in layout and isinstance(row.layout, dict):
            mode = row.layout.get("layoutMode")
            if isinstance(mode, str) and mode in WORKSPACE_LAYOUT_MODES:
                layout["layoutMode"] = mode
        row.layout_version = WORKSPACE_LAYOUT_VERSION
        row.layout = layout
        row.updated_at = datetime.utcnow()

    db.add(row)
    db.commit()
    db.refresh(row)
    return {
        "workspace_key": key,
        **sanitize_workspace_layout(key, row.layout),
        "updated_at": row.updated_at,
        "warnings": [],
    }


@router.get("", response_model=list[UserResponse])
def list_users(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_users")),
):
    return [serialize_user(user) for user in db.query(User).order_by(User.username.asc()).all()]


@router.post("", response_model=UserResponse, status_code=status.HTTP_201_CREATED)
def create_user(
    payload: UserCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_users")),
):
    audit_request = {"ip_address": request_ip(request), "user_agent": request_user_agent(request)}
    username = payload.username.strip()
    if db.query(User).filter(User.username == username).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Пользователь с таким логином уже существует")
    role = validate_role(payload.role)
    ensure_can_create_role(current_user, role)

    user = User(
        username=username,
        full_name=(payload.display_name or "").strip(),
        password_hash=hash_password(payload.password),
        role=role,
        is_active=bool(payload.is_active),
    )
    db.add(user)
    commit_user_change(db)
    db.refresh(user)
    create_event(
        db=db,
        actor=current_user,
        category="users",
        event_type="users.created",
        message_ru=f"{current_user.username} создал пользователя {user.username}",
        message_en=f"{current_user.username} created user {user.username}",
        target_type="user",
        target_id=user.id,
        target_name=user.username,
        metadata={"role": user.role, "is_active": bool(user.is_active)},
        **audit_request,
    )
    return serialize_user(user)


@router.patch("/{user_id}", response_model=UserResponse)
def update_user(
    user_id: int,
    payload: UserUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_users")),
):
    audit_request = {"ip_address": request_ip(request), "user_agent": request_user_agent(request)}
    user = db.query(User).filter(User.id == user_id).populate_existing().with_for_update().first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден")

    next_role = validate_role(payload.role) if payload.role is not None else None
    if current_user.id == user.id and (
        (next_role is not None and next_role != user.role)
        or (payload.is_active is False and bool(user.is_active))
    ):
        create_event(
            db=db,
            actor=current_user,
            category="security",
            event_type="security.forbidden_self_action",
            severity="security",
            message_ru=f"{current_user.username} попытался выполнить запрещённое действие над своей учётной записью",
            message_en=f"{current_user.username} attempted forbidden self-action",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            **audit_request,
        )
    if user.role == ROLE_OWNER and current_user.id != user.id:
        create_event(
            db=db,
            actor=current_user,
            category="security",
            event_type="security.forbidden_owner_modify",
            severity="security",
            message_ru=f"{current_user.username} попытался изменить владельца {user.username}, действие запрещено",
            message_en=f"{current_user.username} attempted forbidden owner modification for {user.username}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            **audit_request,
        )
    ensure_can_modify_user(current_user, user, next_role=next_role, next_active=payload.is_active)
    ensure_not_last_active_owner(db, user, next_role=next_role, next_active=payload.is_active)

    old_username = user.username
    old_full_name = user.full_name
    old_role = user.role
    old_active = bool(user.is_active)
    password_changed = bool(payload.password)

    if payload.username is not None:
        username = payload.username.strip()
        existing = db.query(User).filter(User.username == username, User.id != user.id).first()
        if existing:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Пользователь с таким логином уже существует")
        user.username = username
    if payload.display_name is not None:
        user.full_name = payload.display_name.strip()
    if next_role is not None:
        user.role = next_role
    if payload.is_active is not None:
        user.is_active = bool(payload.is_active)
    if payload.password:
        if current_user.id == user.id and not verify_password(payload.current_password or "", user.password_hash):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Укажите верный текущий пароль")
        user.password_hash = hash_password(payload.password)
    user.updated_at = datetime.utcnow()

    lost_update_authority = (user_has_permission(old_role, PERMISSION_MANAGE_SETTINGS)
                             and not user_has_permission(user.role, PERMISSION_MANAGE_SETTINGS))
    # The offline updater also checks this generation. Publish the fence
    # before the role change can leave a previously signed retry grant behind.
    if password_changed or old_active != bool(user.is_active) or lost_update_authority:
        revoke_account_sessions(db, user.id)
    db.add(user)
    commit_user_change(db)
    db.refresh(user)
    changes = {}
    if old_username != user.username:
        changes["username"] = {"old": old_username, "new": user.username}
    if old_full_name != user.full_name:
        changes["display_name"] = {"old": old_full_name, "new": user.full_name}
    if old_role != user.role:
        changes["role"] = {"old": old_role, "new": user.role}
        create_event(
            db=db,
            actor=current_user,
            category="users",
            event_type="users.role_changed",
            message_ru=f"{current_user.username} изменил роль {user.username}: {old_role} → {user.role}",
            message_en=f"{current_user.username} changed role for {user.username}: {old_role} -> {user.role}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            metadata={"old_role": old_role, "new_role": user.role},
            **audit_request,
        )
    if old_active != bool(user.is_active):
        enabled = bool(user.is_active)
        create_event(
            db=db,
            actor=current_user,
            category="users",
            event_type="users.enabled" if enabled else "users.disabled",
            message_ru=f"{current_user.username} {'включил' if enabled else 'отключил'} пользователя {user.username}",
            message_en=f"{current_user.username} {'enabled' if enabled else 'disabled'} user {user.username}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            metadata={"old_active": old_active, "new_active": enabled},
            **audit_request,
        )
    if password_changed:
        self_change = current_user.id == user.id
        create_event(
            db=db,
            actor=current_user,
            category="users",
            event_type="users.password_changed_self" if self_change else "users.password_reset_by_admin",
            message_ru=f"{current_user.username} изменил свой пароль" if self_change else f"{current_user.username} сбросил пароль пользователя {user.username}",
            message_en=f"{current_user.username} changed own password" if self_change else f"{current_user.username} reset password for {user.username}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            **audit_request,
        )
    if changes:
        create_event(
            db=db,
            actor=current_user,
            category="users",
            event_type="users.updated",
            message_ru=f"{current_user.username} изменил пользователя {user.username}",
            message_en=f"{current_user.username} updated user {user.username}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            metadata={"changed": changes},
            **audit_request,
        )
    return serialize_user(user)


@router.delete("/{user_id}", response_model=UserResponse)
def delete_user(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_users")),
):
    audit_request = {"ip_address": request_ip(request), "user_agent": request_user_agent(request)}
    user = db.query(User).filter(User.id == user_id).populate_existing().with_for_update().first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пользователь не найден")

    if user.role == ROLE_OWNER:
        create_event(
            db=db,
            actor=current_user,
            category="security",
            event_type="security.forbidden_owner_modify",
            severity="security",
            message_ru=f"{current_user.username} attempted forbidden owner modification for {user.username}",
            message_en=f"{current_user.username} attempted forbidden owner modification for {user.username}",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            **audit_request,
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Владельца нельзя удалить")
    if user.id == current_user.id:
        create_event(
            db=db,
            actor=current_user,
            category="security",
            event_type="security.forbidden_self_action",
            severity="security",
            message_ru=f"{current_user.username} attempted forbidden self-action",
            message_en=f"{current_user.username} attempted forbidden self-action",
            target_type="user",
            target_id=user.id,
            target_name=user.username,
            **audit_request,
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя удалить собственную учетную запись")
    can_delete = current_user.role == ROLE_OWNER or (
        current_user.role == ROLE_ADMIN and user.role not in {ROLE_OWNER, ROLE_ADMIN}
    )
    if not can_delete:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=FORBIDDEN_DETAIL)
    if bool(user.is_active) and user.role in {ROLE_OWNER, ROLE_ADMIN} and active_critical_user_count(db, exclude_user_id=user.id) <= 0:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Нельзя удалить последнего критического пользователя")

    response = serialize_user(user)
    target_id = user.id
    target_name = user.username
    target_role = user.role
    revoke_account_sessions(db, user.id)
    db.delete(user)
    db.commit()
    create_event(
        db=db,
        actor=current_user,
        category="users",
        event_type="users.deleted",
        message_ru=f"{current_user.username} удалил пользователя {target_name}",
        message_en=f"{current_user.username} deleted user {target_name}",
        target_type="user",
        target_id=target_id,
        target_name=target_name,
        metadata={"role": target_role},
        **audit_request,
    )
    return response
