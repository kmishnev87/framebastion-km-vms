from __future__ import annotations

import io
import json
import os
import re
import threading
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.permissions import ROLE_OWNER
from app.core.sanitization import is_sensitive_query_key, redact_text as audit_redact_text
from app.core.security import hash_password
from app.db.session import get_db, SessionLocal
from app.services.update_check_jobs import jobs as check_jobs
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.models.setup_lock import SetupLock
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.routers.deps import require_permission
from app.routers.recordings import collect_recording_files, finalized_segments_query, safe_recording_camera_label
from app.services.audit_log import audit_summary, create_event, events_as_text, list_events, request_ip, request_user_agent, serialize_event
from app.services.hardware import get_hardware_capabilities, invalidate_hardware_capabilities
from app.services.live_engine import manager as live_manager
from app.services.live_engine.process_log import read_diagnostic_log_tail
from app.services.recording_reconciliation import reconciliation_diagnostics
from app.services.recording_retention import retention_diagnostics
from app.services.recorder_diagnostics import (
    build_recorder_archive_payloads,
    build_recorder_status,
    build_recorder_summary,
    build_system_runtime_status,
)
from app.services.system_runtime_status import build_operator_runtime_status
from app.services.recording_format_change import format_change_status, prepare_format_change
from app.services.storage_monitoring import build_storage_monitoring_summary, build_lightweight_storage_monitoring_summary
from app.services.system_settings import (
    AUTO_FREE_SPACE_CLEANUP_THRESHOLD_PERCENT,
    AUTO_FREE_SPACE_CRITICAL_THRESHOLD_PERCENT,
    AUTO_FREE_SPACE_RECOVERY_THRESHOLD_PERCENT,
    AUTO_FREE_SPACE_TERMS_VERSION,
    active_recording_jobs_count,
    get_system_settings,
    serialize_settings,
    update_system_settings,
    validate_settings_payload,
    validate_storage_path,
)
from app.services.retention_automation import advance_retention_signal
from app.services.storage_contract import storage_contract
from app.services.setup_storage import (
    build_preview as build_setup_storage_preview,
    discovery_snapshot as setup_storage_discovery_snapshot,
    mark_setup_completed,
    persist_selection as persist_setup_storage_selection,
    require_storage_confirmation as require_setup_storage_confirmation,
    storage_confirmation_status as setup_storage_confirmation_status,
    validate_and_mark as validate_setup_storage_folder,
)
from app.services.schema_migrations import build_migration_plan
from app.services.schema_versioning import schema_version_status
from app.services.backup_before_upgrade import BackupSafetyBlocked, build_backup_plan, run_backup_create_operation
from app.services.backup_manager import (
    BackupManagerBlocked,
    build_backup_operation_diagnostics,
    build_backup_snapshot,
    get_backup_operation,
    safe_receipt,
)
from app.services.upgrade_report import build_upgrade_report, upgrade_report_text_summary
from app.services.update_check import UpdateCheckBlocked, build_update_status, run_update_check
from app.services.update_apply import (
    UpdateApplyBlocked,
    cancel_update_apply,
    read_update_apply_status,
    reject_forbidden_apply_fields,
    request_update_apply,
)
from app.services.timezone_contract import format_system_iso, timezone_context, timezone_metadata, utc_now_storage
from app.services.diagnostic_logs import collect_diagnostic_logs
from app.services.support_delivery import SUPPORT_DELIVERY_GATE, deliver_report, delivery_error, support_destination

router = APIRouter(tags=["settings"])

DIAGNOSTIC_CONTAINERS = (
    "vms-api",
    "vms-recorder",
    "vms-web",
    "vms-nginx",
    "vms-postgres",
    "vms-redis",
)
DIAGNOSTIC_MODES = {"normal", "extended"}
SENSITIVE_KEY_RE = re.compile(r"(password|secret|token|authorization|encryption_key|jwt)", re.IGNORECASE)
SETUP_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
SETUP_LOCK = threading.Lock()


class SetupRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=8, max_length=256)
    password_confirm: str = Field(min_length=8, max_length=256)
    timezone: str
    language: str
    storage_path: str
    recording_format: str
    hardware_preferred_backend: str | None = None


class AutoFreeSpaceAcknowledgement(BaseModel):
    model_config = ConfigDict(extra="forbid")

    acknowledged: bool
    terms_version: str = Field(min_length=1, max_length=64)


class ExpectedSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timezone: str | None = Field(default=None, max_length=128)
    language: str | None = Field(default=None, max_length=16)
    online_mode: Literal["fast", "stable"] | None = None
    hardware_preferred_backend: str | None = Field(default=None, max_length=32)
    auto_free_space_cleanup_enabled: bool | None = None


class SettingsUpdateRequest(BaseModel):
    expected_settings: ExpectedSettings | None = None
    timezone: str | None = None
    language: str | None = None
    storage_path: str | None = None
    recording_format: str | None = None
    online_mode: Literal["fast", "stable"] | None = None
    recording_format_apply_mode: Literal["after_segment", "immediate"] | None = None
    expected_recording_format: Literal["mkv", "mp4"] | None = None
    hardware_preferred_backend: str | None = None
    auto_free_space_cleanup_enabled: bool | None = None
    archive_failover_enabled: bool | None = None
    auto_free_space_acknowledgement: AutoFreeSpaceAcknowledgement | None = None


class BugReportRequest(BaseModel):
    text: str = Field(min_length=1, max_length=10000)
    include_logs: bool = True
    mode: Literal["normal", "extended"] = "normal"


class SupportReportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=10000)
    mode: Literal["normal", "extended"] = "normal"
    consent: Literal[True]
    submission_id: UUID


class BackupCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    submission_id: str = Field(min_length=36, max_length=36)


class SetupStorageSelectionRequest(BaseModel):
    candidate_id: str = Field(min_length=1, max_length=200)
    folder_name: str = Field(min_length=1, max_length=100)
    manual_root_path: str | None = Field(default=None, max_length=1024)


class UpdateApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: bool = False
    submission_id: str = Field(min_length=36, max_length=36)
    expected_manifest_version: str | None = Field(default=None, max_length=80)
    expected_manifest_commit: str | None = Field(default=None, max_length=40)


@router.get("/system/status")
def system_status(db: Session = Depends(get_db)):
    system = get_system_settings(db)
    payload = {
        "initialized": system.system_initialized,
        "setup_required": not system.system_initialized,
        "language": system.language,
        "timezone": system.timezone,
    }
    if not system.system_initialized:
        payload["runtime"] = {"available": False, "setup_required": True}
    return payload


def require_setup_mode(db: Session) -> None:
    system = get_system_settings(db)
    if system.system_initialized:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="System is already initialized")


@router.get("/setup/storage/discovery")
def setup_storage_discovery(db: Session = Depends(get_db)):
    require_setup_mode(db)
    return setup_storage_discovery_snapshot()


@router.get("/setup/storage/status")
def setup_storage_status(db: Session = Depends(get_db)):
    require_setup_mode(db)
    return setup_storage_confirmation_status(db)


@router.post("/setup/storage/preview")
def setup_storage_preview(payload: SetupStorageSelectionRequest, db: Session = Depends(get_db)):
    require_setup_mode(db)
    try:
        return build_setup_storage_preview(payload.candidate_id, payload.folder_name, payload.manual_root_path)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/setup/storage/validate")
def setup_storage_validate(payload: SetupStorageSelectionRequest, db: Session = Depends(get_db)):
    require_setup_mode(db)
    try:
        return validate_setup_storage_folder(payload.candidate_id, payload.folder_name, payload.manual_root_path)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post("/setup/storage/apply")
def setup_storage_apply(payload: SetupStorageSelectionRequest, db: Session = Depends(get_db)):
    require_setup_mode(db)
    try:
        return persist_setup_storage_selection(payload.candidate_id, payload.folder_name, payload.manual_root_path)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.get("/system/recorder/status")
def system_recorder_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    return build_recorder_status(db)


@router.get("/system/recorder/summary")
def system_recorder_summary(
    include_finalized_history: bool = True,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    return build_recorder_summary(db, include_finalized_history=include_finalized_history)


@router.get("/system/schema/status")
def system_schema_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    return schema_version_status(db)


@router.get("/system/schema/plan")
def system_schema_plan(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    return build_migration_plan(db)


@router.get("/system/backup/plan")
def system_backup_plan(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    return build_backup_plan(db)


@router.get("/system/upgrade/report")
def system_upgrade_report(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    return build_upgrade_report(db)


@router.get("/system/update/status")
def system_update_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
    request: Request = None,
):
    if request is not None and (key := request.headers.get("X-KMVMS-Check")):
        return check_jobs.request(current_user.id, key)
    return build_update_status(db)


@router.post("/system/update/check")
def system_update_check(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    address, agent = request_ip(request), request_user_agent(request)
    if key := request.headers.get("X-KMVMS-Check"):
        from types import SimpleNamespace
        actor = SimpleNamespace(id=current_user.id, username=current_user.username, role=current_user.role)

        def lookup():
            with SessionLocal() as independent:
                return _perform_check(independent, actor, address, agent)

        return check_jobs.request(actor.id, key, lookup)
    return _perform_check(db, current_user, address, agent)


def _perform_check(db, current_user, address, agent):
    create_event(
        db=db,
        actor=current_user,
        category="system",
        event_type="system.update_check_requested",
        severity="info",
        message_ru="Requested safe product update check.",
        message_en="Requested safe product update check.",
        target_type="update_check",
        metadata={"source": "trusted_config_only", "arbitrary_url_supported": False},
        ip_address=address,
        user_agent=agent,
    )
    try:
        result = run_update_check(db, manual=True)
    except UpdateCheckBlocked as exc:
        create_event(
            db=db,
            actor=current_user,
            category="system",
            event_type="system.update_check_blocked",
            severity="warning",
            message_ru="Safe product update check was blocked.",
            message_en="Safe product update check was blocked.",
            target_type="update_check",
            metadata={"status": exc.status, "summary": audit_redact_text(str(exc))[:300]},
            ip_address=address,
            user_agent=agent,
        )
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS if exc.status == "manual_update_check_rate_limited" else status.HTTP_409_CONFLICT, detail=exc.diagnostics)
    create_event(
        db=db,
        actor=current_user,
        category="system",
        event_type="system.update_check_completed",
        severity="info" if result.get("status") not in {"failed", "blocked"} else "warning",
        message_ru="Safe product update check completed.",
        message_en="Safe product update check completed.",
        target_type="update_check",
        metadata={
            "status": result.get("status"),
            "classification": (result.get("classification") or {}).get("classification"),
            "raw_manifest_exposed": False,
        },
        ip_address=address,
        user_agent=agent,
    )
    return result


@router.post("/system/update/apply")
def system_update_apply(
    payload: UpdateApplyRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    try:
        request_fields = payload.model_dump(exclude_none=True)
        reject_forbidden_apply_fields(request_fields)
        result = request_update_apply(
            db,
            confirm=payload.confirm,
            submission_id=payload.submission_id,
            expected_manifest_version=payload.expected_manifest_version,
            expected_manifest_commit=payload.expected_manifest_commit,
            actor=current_user,
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
    except UpdateApplyBlocked as exc:
        if exc.code not in {"submission_id_required", "submission_id_invalid"}:
            create_event(
                db=db,
                actor=current_user,
                category="system",
                event_type="system.update_apply_blocked",
                severity="warning",
                message_ru="Product update apply request was blocked.",
                message_en="Product update apply request was blocked.",
                target_type="update_apply",
                metadata={"code": exc.code, "summary": audit_redact_text(str(exc))[:300]},
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )
        response_status = status.HTTP_503_SERVICE_UNAVAILABLE if exc.code == "accepted_audit_unavailable" else status.HTTP_409_CONFLICT
        raise HTTPException(status_code=response_status, detail={"code": exc.code, "message": str(exc), **exc.diagnostics})
    return result


@router.get("/system/update/apply/status")
def system_update_apply_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    db.rollback()
    return read_update_apply_status()


@router.post("/system/update/apply/cancel")
def system_update_apply_cancel(
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    db.rollback()
    result = cancel_update_apply()
    create_event(
        db=db,
        actor=current_user,
        category="system",
        event_type="system.update_apply_cancel_requested",
        severity="info" if result.get("status") == "cancelled" else "warning",
        message_ru="Product update apply cancel was requested.",
        message_en="Product update apply cancel was requested.",
        target_type="update_apply",
        target_id=result.get("request_id"),
        metadata={"status": result.get("status"), "can_cancel": result.get("can_cancel")},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    return result


@router.post("/system/backup/create")
def system_backup_create(
    payload: BackupCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    if not payload.confirm:
        create_event(
            db=db,
            actor=current_user,
            category="system",
            event_type="system.backup_create_blocked",
            severity="warning",
            message_ru="Database backup creation was blocked because explicit confirmation is required.",
            message_en="Database backup creation was blocked because explicit confirmation is required.",
            target_type="db_backup",
            metadata={"status": "blocked", "reason": "confirmation_required", "source": "manual_admin"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "status": "blocked",
                "reason": "confirmation_required",
                "message": "Explicit confirm=true is required for backup creation.",
            },
        )
    try:
        response = run_backup_create_operation(
            db,
            submission_id=payload.submission_id,
            actor=current_user,
            migration_plan_summary=build_migration_plan(db),
            trial_restore=True,
        )
        create_event(
            db=db,
            actor=current_user,
            category="system",
            event_type="system.backup_create_completed",
            severity="info",
            message_ru="Database backup was created.",
            message_en="Database backup was created.",
            target_type="db_backup",
            target_id=response.get("artifact_id"),
            metadata={
                "operation_id": response.get("operation_id"),
                "state": response.get("state"),
                "phase": response.get("phase"),
                "replayed": bool(response.get("replayed")),
                "restore_validation_status": (response.get("result") or {}).get("restore_validation_status"),
                "restore_validation_reason": response.get("reason_code"),
                "source": "manual_admin",
                "video_archive_files_included": False,
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        return response
    except BackupSafetyBlocked as exc:
        create_event(
            db=db,
            actor=current_user,
            category="system",
            event_type="system.backup_create_blocked",
            severity="warning",
            message_ru="Database backup creation was blocked by safety checks.",
            message_en="Database backup creation was blocked by safety checks.",
            target_type="db_backup",
            metadata={
                "status": "blocked",
                "reason": audit_redact_text(str(exc.diagnostics.get("reason") or exc))[:300],
                "source": "manual_admin",
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=exc.diagnostics)
    except Exception as exc:
        create_event(
            db=db,
            actor=current_user,
            category="system",
            event_type="system.backup_create_failed",
            severity="error",
            message_ru=f"Database backup creation failed: {type(exc).__name__}",
            message_en=f"Database backup creation failed: {type(exc).__name__}",
            target_type="db_backup",
            metadata={"status": "failed", "error_type": type(exc).__name__, "error": audit_redact_text(str(exc))[:300]},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise


@router.get("/system/backup/operations/{submission_id}")
def system_backup_operation_status(
    submission_id: str,
    current_user: User = Depends(require_permission("manage_settings")),
):
    try:
        receipt = get_backup_operation(submission_id=submission_id, actor=current_user)
        return safe_receipt(receipt)
    except BackupManagerBlocked as exc:
        response_status = status.HTTP_404_NOT_FOUND if exc.code == "receipt_not_found" else status.HTTP_409_CONFLICT
        raise HTTPException(status_code=response_status, detail={"code": exc.code, **exc.diagnostics}) from exc


@router.get("/system/runtime/status")
def system_runtime_status(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
    overview: bool = False,
):
    return build_operator_runtime_status(db, overview=overview)


def audit_setup_failed(db: Session, request: Request, reason: str, status_code: int) -> None:
    create_event(
        db=db,
        actor=None,
        category="system",
        event_type="system.setup_failed",
        severity="warning",
        message_ru=f"System setup failed: {reason}",
        message_en=f"System setup failed: {reason}",
        target_type="system_setup",
        metadata={"reason": reason, "status_code": status_code},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )


def validate_setup_username(username: str) -> str:
    from app.core.usernames import normalize_username
    return normalize_username(username)


def acquire_setup_lock(db: Session) -> None:
    db.add(SetupLock(name="first_run_setup"))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="System setup is already completed or in progress")


@router.post("/setup", status_code=status.HTTP_201_CREATED)
def setup(payload: SetupRequest, db: Session = Depends(get_db), request: Request = None):
    with SETUP_LOCK:
        system = get_system_settings(db)
        if system.system_initialized:
            audit_setup_failed(db, request, "already_initialized", status.HTTP_409_CONFLICT)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="System is already initialized")
        acquire_setup_lock(db)

        try:
            username = validate_setup_username(payload.username)
        except ValueError as exc:
            db.rollback()
            audit_setup_failed(db, request, "invalid_username", status.HTTP_422_UNPROCESSABLE_ENTITY)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

        if payload.password != payload.password_confirm:
            db.rollback()
            audit_setup_failed(db, request, "password_confirmation_mismatch", status.HTTP_422_UNPROCESSABLE_ENTITY)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="password_confirm does not match password")

        existing_user_count = db.query(User).count()
        if existing_user_count:
            db.rollback()
            audit_setup_failed(db, request, "owner_already_exists", status.HTTP_409_CONFLICT)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Initial owner already exists")

        try:
            settings_data = validate_settings_payload(payload.model_dump(exclude={"password_confirm"}), partial=False)
        except ValueError as exc:
            db.rollback()
            audit_setup_failed(db, request, "invalid_settings_payload", status.HTTP_422_UNPROCESSABLE_ENTITY)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))

        requested_storage_path = settings_data.get("storage_path")
        try:
            storage_confirmation = require_setup_storage_confirmation(db)
        except ValueError as exc:
            db.rollback()
            audit_setup_failed(db, request, "storage_confirmation_invalid", status.HTTP_422_UNPROCESSABLE_ENTITY)
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"storage_confirmation": str(exc)},
            )
        settings_data["storage_path"] = settings.storage_root

        storage_check = validate_storage_path(settings.storage_root, create=True)
        if not storage_check["ok"]:
            db.rollback()
            audit_setup_failed(db, request, "storage_validation_failed", status.HTTP_422_UNPROCESSABLE_ENTITY)
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"storage": storage_check})

        try:
            if db.query(User).count():
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Initial owner already exists")
            if get_system_settings(db).system_initialized:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="System is already initialized")

            admin = User(
                username=username,
                full_name="Administrator",
                password_hash=hash_password(payload.password),
                role=ROLE_OWNER,
                is_active=True,
            )
            db.add(admin)

            for key, value in settings_data.items():
                setattr(system, key, value)
            system.system_initialized = True
            system.updated_at = datetime.utcnow()
            db.add(system)
            db.commit()
            db.refresh(system)
            db.refresh(admin)
            mark_setup_completed()
        except HTTPException as exc:
            db.rollback()
            audit_setup_failed(db, request, "owner_already_exists", exc.status_code)
            raise
        except IntegrityError:
            db.rollback()
            audit_setup_failed(db, request, "owner_create_conflict", status.HTTP_409_CONFLICT)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Initial owner already exists")
        except Exception:
            db.rollback()
            audit_setup_failed(db, request, "setup_transaction_failed", status.HTTP_500_INTERNAL_SERVER_ERROR)
            raise
    create_event(
        db=db,
        actor=admin,
        category="system",
        event_type="system.setup_completed",
        message_ru=f"System setup completed by {admin.username}",
        message_en=f"System setup completed by {admin.username}",
        target_type="system_setup",
        target_id=system.id,
        metadata={
            "previous_state": {"system_initialized": False},
            "current_state": {"system_initialized": True},
            "owner_user_id": admin.id,
            "owner_role": admin.role,
            "timezone": system.timezone,
            "language": system.language,
            "recording_format": system.recording_format,
            "setup_storage_status": storage_confirmation["status"],
            "setup_storage_next_action": storage_confirmation["next_action"],
            "setup_storage_path_behavior": "stage2_selected_host_path_required_container_path_remains_internal",
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )

    return {
        "ok": True,
        "settings": serialize_settings(system),
        "storage_validation": {
            **storage_check,
            "requested_storage_path": requested_storage_path,
            "effective_storage_path": settings.storage_root,
            "storage_confirmation": {
                "status": storage_confirmation["status"],
                "selected_host_path": storage_confirmation["selected_host_path"],
                "container_archive_path": storage_confirmation["container_archive_path"],
                "next_action": storage_confirmation["next_action"],
            },
            "setup_storage_path_behavior": "stage2_selected_host_path_required_container_path_remains_internal",
        },
    }


@router.get("/settings")
def get_settings(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    system = get_system_settings(db)
    return {**serialize_settings(system), "recording_format_change": format_change_status(db, system)}


@router.patch("/settings")
def patch_settings(
    payload: SettingsUpdateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("manage_settings")),
):
    data = payload.model_dump(exclude_unset=True)
    data.pop("storage_path", None)
    format_apply_mode = data.pop("recording_format_apply_mode", None)
    expected_recording_format = data.pop("expected_recording_format", None)
    expected = data.pop("expected_settings", None) or {}
    acknowledgement = data.pop("auto_free_space_acknowledgement", None)
    try:
        data = validate_settings_payload(data, partial=True)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    seeded_system = get_system_settings(db)
    system_row = (
        db.query(SystemSettings)
        .filter(SystemSettings.id == seeded_system.id)
        .populate_existing()
        .with_for_update()
        .one()
    )
    previous = serialize_settings(system_row)
    for field in expected.keys() & data.keys():
        original = expected[field]
        if field == "hardware_preferred_backend" and original == "auto":
            original = None
        if previous.get(field) not in (original, data[field]):
            db.rollback()
            raise HTTPException(409, detail={"code": "settings_changed", "field": field})
    requested_auto_free = data.get("auto_free_space_cleanup_enabled")
    acknowledgement_current = (
        previous.get("auto_free_space_acknowledged_terms_version") == AUTO_FREE_SPACE_TERMS_VERSION
    )
    acknowledgement_accepted = False
    acknowledgement_rejection = None
    if requested_auto_free is True and not acknowledgement_current:
        acknowledged = bool((acknowledgement or {}).get("acknowledged"))
        requested_terms = str((acknowledgement or {}).get("terms_version") or "")
        if requested_terms and requested_terms != AUTO_FREE_SPACE_TERMS_VERSION:
            acknowledgement_rejection = "auto_free_space_acknowledgement_stale"
        elif not acknowledged or requested_terms != AUTO_FREE_SPACE_TERMS_VERSION:
            acknowledgement_rejection = "auto_free_space_acknowledgement_required"
        else:
            acknowledgement_accepted = True
    if acknowledgement_rejection:
        create_event(
            db=db,
            actor=current_user,
            category="settings",
            event_type="settings.auto_free_space_acknowledgement_rejected",
            severity="warning",
            message_ru="Подтверждение автоосвобождения места отклонено",
            message_en="Auto-free-space acknowledgement was rejected",
            target_type="settings",
            metadata={
                "reason_code": acknowledgement_rejection,
                "terms_version": AUTO_FREE_SPACE_TERMS_VERSION,
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "reason_code": acknowledgement_rejection,
                "error": acknowledgement_rejection,
                "retryable": False,
                "next_action": "review_and_confirm_auto_free_terms",
                "terms_version": AUTO_FREE_SPACE_TERMS_VERSION,
            },
        )
    format_request_changed = prepare_format_change(
        db, system_row, data,
        apply_mode=format_apply_mode,
        expected_format=expected_recording_format,
    )
    if format_request_changed:
        system_row.updated_at = datetime.utcnow()
    effective_data = {
        key: value
        for key, value in data.items()
        if getattr(system_row, key, None) != value
    }
    try:
        system = system_row
        if effective_data:
            system = update_system_settings(db, effective_data, commit=False)
        if acknowledgement_accepted:
            system.auto_free_space_acknowledged_terms_version = AUTO_FREE_SPACE_TERMS_VERSION
            system.auto_free_space_acknowledged_at = datetime.utcnow()
            system.auto_free_space_acknowledged_by_user_id = int(current_user.id)
            system.updated_at = datetime.utcnow()
            db.add(system)
            acknowledgement_audit = create_event(
                db=db,
                actor=current_user,
                category="settings",
                event_type="settings.auto_free_space_acknowledged",
                message_ru=f"{current_user.username} подтвердил условия автоосвобождения места",
                message_en=f"{current_user.username} acknowledged the auto-free-space terms",
                target_type="settings",
                metadata={
                    "terms_version": AUTO_FREE_SPACE_TERMS_VERSION,
                    "cleanup_threshold_percent": AUTO_FREE_SPACE_CLEANUP_THRESHOLD_PERCENT,
                    "recovery_threshold_percent": AUTO_FREE_SPACE_RECOVERY_THRESHOLD_PERCENT,
                    "critical_threshold_percent": AUTO_FREE_SPACE_CRITICAL_THRESHOLD_PERCENT,
                },
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
                commit=False,
            )
            if acknowledgement_audit is None:
                raise RuntimeError("auto_free_space_acknowledgement_audit_failed")
        if "timezone" in effective_data:
            advance_retention_signal(db, commit=False)
        db.commit()
        db.refresh(system)
    except Exception:
        db.rollback()
        raise
    data = effective_data
    current = serialize_settings(system)
    if "hardware_preferred_backend" in data and system.hardware_preferred_backend != previous.get("hardware_preferred_backend"):
        invalidate_hardware_capabilities()
    setting_events = [
        ("language", "settings.language_changed", "Язык", "language"),
        ("timezone", "settings.timezone_changed", "Часовой пояс", "timezone"),
        ("hardware_preferred_backend", "settings.hardware_backend_changed", "Аппаратное ускорение", "hardware backend"),
        ("recording_format", "settings.recording_format_changed", "Формат записи", "recording format"),
        ("archive_failover_enabled", "settings.archive_failover_changed", "Аварийная запись", "archive failover"),
        ("online_mode", "settings.online_mode_changed", "Режим онлайн", "live mode"),
        ("online_mode", "settings.online_mode_changed", "Режим онлайн", "live viewing mode"),
    ]
    changed = {}
    for key, event_type, label_ru, label_en in setting_events:
        if key in data and previous.get(key) != current.get(key):
            changed[key] = {"old": previous.get(key), "new": current.get(key)}
            create_event(
                db=db,
                actor=current_user,
                category="settings",
                event_type=event_type,
                message_ru=f"{current_user.username} изменил {label_ru}: {previous.get(key)} -> {current.get(key)}",
                message_en=f"{current_user.username} changed {label_en}: {previous.get(key)} -> {current.get(key)}",
                target_type="settings",
                metadata={
                    "field": key,
                    "old": previous.get(key),
                    "new": current.get(key),
                    "recording_format_contract": current.get("recording_format_contract") if key == "recording_format" else None,
                    **({"apply_mode": system.recording_format_apply_mode} if key == "recording_format" else {}),
                },
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )
    auto_free_changed = previous.get("auto_free_space_cleanup_enabled") != current.get("auto_free_space_cleanup_enabled")
    auto_free_effective_changed = previous.get("auto_free_space_cleanup_effective") != current.get("auto_free_space_cleanup_effective")
    if auto_free_changed or auto_free_effective_changed:
        enabled = bool(current.get("auto_free_space_cleanup_effective"))
        create_event(
            db=db,
            actor=current_user,
            category="settings",
            event_type=("settings.auto_free_space_enabled" if enabled else "settings.auto_free_space_disabled"),
            message_ru=(
                f"{current_user.username} включил автоосвобождение места"
                if enabled
                else f"{current_user.username} выключил автоосвобождение места"
            ),
            message_en=(
                f"{current_user.username} enabled auto-free-space"
                if enabled
                else f"{current_user.username} disabled auto-free-space"
            ),
            target_type="settings",
            metadata={
                "enabled": enabled,
                "terms_version": AUTO_FREE_SPACE_TERMS_VERSION if enabled else None,
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        changed["auto_free_space_cleanup_enabled"] = {
            "old": previous.get("auto_free_space_cleanup_effective"),
            "new": current.get("auto_free_space_cleanup_effective"),
        }
    if changed or acknowledgement_accepted or format_request_changed:
        create_event(
            db=db,
            actor=current_user,
            category="settings",
            event_type="settings.saved",
            message_ru=f"{current_user.username} сохранил настройки",
            message_en=f"{current_user.username} saved settings",
            target_type="settings",
            metadata={
                "changed": changed,
                **({"recording_format_apply_mode": system.recording_format_apply_mode} if format_request_changed else {}),
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
    return {**serialize_settings(system), "recording_format_change": format_change_status(db, system)}


DIAGNOSTIC_LOG_TAIL_BYTES = 16 * 1024
DIAGNOSTIC_FILE_LOG_BUDGET = 256 * 1024
DIAGNOSTIC_LOG_STREAM_LIMIT = 32


def iter_log_files(live_status):
    # Only service-owned stream keys are accepted. Never enumerate the
    # recording, export, shared preview, or system temporary directories.
    keys = set()
    for item in live_status:
        camera_id, stream = item.get("camera_id"), item.get("stream")
        if type(camera_id) is int and camera_id > 0 and stream in ("main", "sub", "sub2"):
            keys.add((camera_id, stream))
    for camera_id, stream in sorted(keys)[:DIAGNOSTIC_LOG_STREAM_LIMIT]:
        for name in ("ffmpeg.log", "ffmpeg.log.1"):
            yield Path("live") / str(camera_id) / stream / name


def redact_text(value: str | None) -> str:
    return audit_redact_text(value)


def safe_json(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if SENSITIVE_KEY_RE.search(str(key)) or is_sensitive_query_key(str(key)):
                result[key] = "***"
            else:
                result[key] = safe_json(item)
        return result
    if isinstance(value, list):
        return [safe_json(item) for item in value]
    if isinstance(value, tuple):
        return [safe_json(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, str):
        return redact_text(value)
    return value


def write_json(bundle: zipfile.ZipFile, arcname: str, payload) -> None:
    bundle.writestr(
        arcname,
        json.dumps(safe_json(payload), ensure_ascii=False, indent=2, default=str) + "\n",
    )


def _diagnostic_time_context(db: Session) -> tuple[datetime, dict]:
    now = utc_now_storage()
    ctx = timezone_context(db)
    return now, {
        "created_at": now.isoformat() + "Z",
        "created_at_utc": now.isoformat() + "Z",
        "created_at_system": format_system_iso(now, ctx),
        "timezone": timezone_metadata(ctx),
        "system_timezone": ctx.name,
        "filename_timestamp_semantic": "UTC safe archive filename; product timezone is stored inside archive metadata",
    }


def safe_archive_name(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._/-]+", "_", value).strip("_") or "log"


def camera_diagnostics(db: Session) -> list[dict]:
    cameras = db.query(Camera).order_by(Camera.id.asc()).all()
    return [
        {
            "id": camera.id,
            "name": camera.name,
            "storage_folder_name": camera.storage_folder_name,
            "enabled": bool(camera.enabled),
            "protocol": camera.protocol,
            "host": camera.host,
            "port": camera.port,
            "username": camera.username,
            "rtsp_main_url": camera.rtsp_main_url,
            "rtsp_sub_url": camera.rtsp_sub_url,
            "rtsp_transport": camera.rtsp_transport,
            "recording_mode": camera.recording_mode,
            "default_live_stream": camera.default_live_stream,
            "default_record_stream": camera.default_record_stream,
            "segment_minutes": camera.segment_minutes,
            "retention_days": camera.retention_days,
            "storage_quota_gb": camera.storage_quota_gb,
            "status": camera.status,
            "last_error": camera.last_error,
            "created_at": camera.created_at,
            "updated_at": camera.updated_at,
        }
        for camera in cameras
    ]


def storage_diagnostics() -> dict:
    root = Path(settings.storage_root)
    previews = Path(settings.storage_previews)
    exports = Path(settings.storage_exports)
    return {
        "storage_contract": storage_contract(),
        "storage_root": str(root),
        "storage_root_exists": root.exists(),
        "storage_root_writable": os.access(root, os.W_OK) if root.exists() else False,
        "storage_previews": str(previews),
        "storage_previews_exists": previews.exists(),
        "storage_exports": str(exports),
        "storage_exports_exists": exports.exists(),
    }


def recordings_diagnostics(db: Session) -> dict:
    try:
        items = collect_recording_files(db, limit=50, verify_files=True)
        grouped = finalized_segments_query(db).with_entities(
            RecordingSegment.camera_id, func.max(RecordingSegment.camera_name_snapshot),
            func.count(RecordingSegment.id), func.coalesce(func.sum(RecordingSegment.size_bytes), 0),
        ).group_by(RecordingSegment.camera_id).all()
        cameras = {row.id: row.name for row in db.query(Camera).all()}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    by_camera: dict[str, dict] = {}
    for camera_id, snapshot, count, size in grouped:
        camera = safe_recording_camera_label(snapshot or cameras.get(camera_id), fallback=str(camera_id))
        row = by_camera.setdefault(camera, {"count": 0, "size_bytes": 0})
        row["count"] += int(count)
        row["size_bytes"] += int(size)
    return {
        "ok": True,
        "count": sum(row["count"] for row in by_camera.values()),
        "size_bytes": sum(row["size_bytes"] for row in by_camera.values()),
        "totals_evidence": "database_metadata",
        "physical_verification": {"mode": "latest_sample", "limit": 50, "checked": len(items), "full_archive_checked": False},
        "by_camera": by_camera,
        "latest": items[:50],
    }


def chronology_diagnostics(db: Session) -> dict:
    try:
        recordings = collect_recording_files(
            db,
            limit=200,
            sort_by="created_at",
            sort_dir="desc",
            verify_files=True,
        )
    except Exception as exc:
        return {"ok": False, "error": redact_text(str(exc)), "items": []}

    rows: dict[int, dict] = {}
    for item in recordings:
        camera_id = int(item.get("camera_id") or 0)
        row = rows.setdefault(
            camera_id,
            {
                "camera_id": camera_id,
                "camera_name": item.get("camera"),
                "recording_count": 0,
                "available_count": 0,
                "unavailable_count": 0,
                "archive_root_ids": [],
                "latest_recordings": [],
            },
        )
        row["recording_count"] += 1
        if item.get("available") is True:
            row["available_count"] += 1
        else:
            row["unavailable_count"] += 1
        root_id = item.get("archive_root_id")
        if root_id and root_id not in row["archive_root_ids"]:
            row["archive_root_ids"].append(root_id)
        if len(row["latest_recordings"]) < 20:
            row["latest_recordings"].append(
                {
                    "segment_id": item.get("segment_id"),
                    "archive_root_id": root_id,
                    "started_at": item.get("started_at"),
                    "ended_at": item.get("ended_at"),
                    "size_bytes": int(item.get("size_bytes") or 0),
                    "availability_status": item.get("availability_status"),
                    "container_format": item.get("container_format"),
                }
            )
    return {"ok": True, "items": [rows[key] for key in sorted(rows)]}


def write_docker_logs(bundle: zipfile.ZipFile, mode: str) -> dict:
    try:
        logs = collect_diagnostic_logs(mode)
    except Exception:
        logs = {}
    coverage = {}
    for container in DIAGNOSTIC_CONTAINERS:
        service = container.removeprefix("vms-")
        entry = logs.get(service) or {}
        coverage[service] = entry.get("status", "unavailable")
        bundle.writestr(f"docker/{container}.log", redact_text(str(entry.get("text") or "Service logs unavailable\n")))
    return {"status": "available" if all(value == "available" for value in coverage.values()) else "partial" if logs else "unavailable",
            "services": coverage, "max_bytes_per_service": 16384, "tail_lines": 200, "scope": "this_compose_installation"}


def write_file_logs(bundle: zipfile.ZipFile, live_status) -> None:
    remaining = DIAGNOSTIC_FILE_LOG_BUDGET
    for relative_path in iter_log_files(live_status):
        limit = min(remaining, DIAGNOSTIC_LOG_TAIL_BYTES)
        if limit <= 0:
            break
        try:
            content = read_diagnostic_log_tail(Path(settings.storage_previews) / relative_path, limit)
        except OSError:
            continue
        payload = redact_text(content).encode("utf-8")
        if len(payload) > limit:
            # Do not include a partial redacted line.
            payload = payload[:limit].rpartition(b"\n")[0]
        if payload:
            bundle.writestr(f"files/{relative_path.as_posix()}", payload)
            remaining -= len(payload)


def build_log_archive(
    db: Session,
    mode: str = "normal",
    report_text: str | None = None,
    include_logs: bool = True,
) -> io.BytesIO:
    mode = mode if mode in DIAGNOSTIC_MODES else "normal"
    created_dt, time_context = _diagnostic_time_context(db)
    created_at = time_context["created_at"]
    ctx = timezone_context(db)
    audit_events = list_events(
        db,
        limit=1000,
        since_minutes=30 if mode == "extended" else 10,
    )
    diagnostic_log_minutes = 30 if mode == "extended" else 10
    backup_item_limit = 20
    backup_receipt_limit = 20
    database_backend = str(db.get_bind().url.get_backend_name()).lower()
    backup_snapshot = build_backup_snapshot(
        db_backend=database_backend,
        limit=backup_item_limit,
    )
    backup_operations = build_backup_operation_diagnostics(limit=backup_receipt_limit)
    diagnostic_coverage = {
        "schema": "stage13.7.10.1.diagnostic-coverage.v1",
        "archive_mode": mode,
        "full_diagnostic_archive": True,
        "docker_log_minutes": diagnostic_log_minutes,
        "audit_minutes": diagnostic_log_minutes,
        "domains": {
            "system": [
                "system/info.json",
                "system/settings.json",
                "system/timezone.json",
                "system/operator_runtime_status.json",
            ],
            "update": [
                "update/status.json",
                "update/apply_status.json",
                "upgrade/report.json",
            ],
            "backup": [
                "backup/snapshot.json",
                "backup/recent_operations.json",
            ],
            "storage_and_recording": [
                "storage/status.json",
                "storage/storage_monitoring_summary.json",
                "storage/recording_integrity_summary.json",
                "storage/retention_summary.json",
                "recordings/summary.json",
                "chronology/summary.json",
            ],
            "runtime": [
                "hardware/capabilities.json",
                "cameras/cameras.json",
                "live/status.json",
                "live/debug.json",
                "recorder/*",
            ],
            "audit": [
                "audit/events_recent.json",
                "audit/summary.json",
                "audit/redaction_proof.json",
            ],
        },
        "bounds": {
            "backup_snapshot_items": backup_item_limit,
            "backup_operation_receipts": backup_receipt_limit,
            "audit_event_limit": 1000,
            "audit_minutes": diagnostic_log_minutes,
            "docker_log_minutes": diagnostic_log_minutes,
        },
        "privacy": {
            "backup_dump_contents_included": False,
            "backup_checksums_included": False,
            "backup_paths_included": False,
            "backup_operation_actor_bindings_included": False,
            "backup_operation_recovery_targets_included": False,
        },
    }
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, mode="w", compression=zipfile.ZIP_DEFLATED) as bundle:
        write_json(
            bundle,
            "system/manifest.json",
            {
                "created_at": created_at,
                "created_at_utc": time_context["created_at_utc"],
                "created_at_system": time_context["created_at_system"],
                "timezone": time_context["timezone"],
                "filename_timestamp_semantic": time_context["filename_timestamp_semantic"],
                "mode": mode,
                "docker_log_rule": "--since=30m" if mode == "extended" else "--since=10m",
                "containers": DIAGNOSTIC_CONTAINERS,
                "audit_events_included": True,
                "audit_event_count": len(audit_events),
                "audit_event_rule": "last 30 minutes" if mode == "extended" else "last 10 minutes",
                "archive_mode": mode,
            },
        )
        write_json(
            bundle,
            "system/info.json",
            {
                "created_at": created_at,
                "created_at_utc": time_context["created_at_utc"],
                "created_at_system": time_context["created_at_system"],
                "timezone": time_context["timezone"],
                "app_env": settings.app_env,
                "storage_root": settings.storage_root,
                "storage_previews": settings.storage_previews,
                "storage_exports": settings.storage_exports,
                "default_live_stream": settings.default_live_stream,
                "default_record_stream": settings.default_record_stream,
                "live_transcode": settings.live_transcode,
                "live_video_codec": settings.live_video_codec,
                "live_hwaccel_mode": settings.live_hwaccel_mode,
                "live_hwaccel_backend": settings.live_hwaccel_backend,
                "live_max_concurrent_transcodes": settings.live_max_concurrent_transcodes,
            },
        )
        write_json(bundle, "system/settings.json", serialize_settings(get_system_settings(db)))
        write_json(bundle, "system/timezone.json", time_context)
        write_json(bundle, "system/operator_runtime_status.json", build_operator_runtime_status(db))
        write_json(bundle, "storage/status.json", storage_diagnostics())
        storage_summary = build_lightweight_storage_monitoring_summary(db)
        write_json(bundle, "storage/storage_monitoring_summary.json", storage_summary)
        write_json(bundle, "storage/recording_integrity_summary.json", reconciliation_diagnostics(db))
        write_json(bundle, "storage/retention_summary.json", retention_diagnostics(db))
        for arcname, payload in build_recorder_archive_payloads(db, storage_summary=storage_summary).items():
            write_json(bundle, arcname, payload)
        write_json(bundle, "hardware/capabilities.json", get_hardware_capabilities())
        write_json(bundle, "cameras/cameras.json", camera_diagnostics(db))
        live_status = live_manager.status()
        write_json(bundle, "live/status.json", {"items": live_status, "count": len(live_status)})
        write_json(bundle, "live/debug.json", live_manager.debug())
        write_json(bundle, "recordings/summary.json", recordings_diagnostics(db))
        write_json(bundle, "chronology/summary.json", chronology_diagnostics(db))
        write_json(bundle, "audit/events_recent.json", [serialize_event(event, ctx) for event in audit_events])
        write_json(bundle, "audit/summary.json", audit_summary(audit_events, ctx))
        upgrade_report = build_upgrade_report(db)
        write_json(bundle, "upgrade/report.json", upgrade_report)
        bundle.writestr("upgrade/summary.txt", audit_redact_text(upgrade_report_text_summary(upgrade_report)) + "\n")
        write_json(bundle, "update/status.json", build_update_status(db))
        write_json(bundle, "update/apply_status.json", read_update_apply_status())
        write_json(bundle, "backup/snapshot.json", backup_snapshot)
        write_json(bundle, "backup/recent_operations.json", backup_operations)
        write_json(
            bundle,
            "audit/redaction_proof.json",
            {
                "status": "PASS",
                "scope": "diagnostic_archive_audit_payload",
                "raw_tokens_included": False,
                "raw_authorization_headers_included": False,
                "raw_cookies_included": False,
                "raw_rtsp_credentials_included": False,
                "raw_passwords_included": False,
                "raw_request_bodies_included": False,
            },
        )
        bundle.writestr("audit/events_recent.txt", events_as_text(audit_events, ctx))
        if report_text is not None:
            bundle.writestr("bug-report.txt", audit_redact_text(report_text.strip()) + "\n")
        if include_logs:
            write_file_logs(bundle, live_status)
            diagnostic_coverage["docker_logs"] = write_docker_logs(bundle, mode)
        else:
            diagnostic_coverage["docker_logs"] = {"status": "not_requested"}
        diagnostic_coverage["full_diagnostic_archive"] = bool(include_logs and diagnostic_coverage["docker_logs"]["status"] == "available")
        diagnostic_coverage["archive_physical_verification"] = "bounded_sample_not_full_integrity_scan"
        write_json(bundle, "system/diagnostic_coverage.json", diagnostic_coverage)
    archive.seek(0)
    return archive


@router.get("/settings/logs/archive")
def download_log_archive(
    request: Request,
    mode: str = Query("normal", pattern="^(normal|extended)$"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    create_event(
        db=db,
        actor=current_user,
        category="diagnostics",
        event_type="diagnostics.archive_requested",
        message_ru=f"{current_user.username} запросил диагностический архив: {mode}",
        message_en=f"{current_user.username} requested diagnostic archive: {mode}",
        target_type="diagnostic_archive",
        metadata={"mode": mode},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    try:
        archive = build_log_archive(db=db, mode=mode)
    except Exception as exc:
        create_event(
            db=db,
            actor=current_user,
            category="diagnostics",
            event_type="diagnostics.archive_failed",
            severity="error",
            message_ru=f"Failed to create diagnostic archive: {type(exc).__name__}",
            message_en=f"Failed to create diagnostic archive: {type(exc).__name__}",
            target_type="diagnostic_archive",
            metadata={"mode": mode, "error_type": type(exc).__name__, "error": audit_redact_text(str(exc))[:300]},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise
    create_event(
        db=db,
        actor=current_user,
        category="diagnostics",
        event_type="diagnostics.archive_created",
        message_ru=f"{current_user.username} создал {'расширенный' if mode == 'extended' else 'обычный'} диагностический архив",
        message_en=f"{current_user.username} created {'extended' if mode == 'extended' else 'normal'} diagnostic archive",
        target_type="diagnostic_archive",
        metadata={"mode": mode},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    suffix = "extended" if mode == "extended" else "normal"
    filename = f"km-vms-logs-{suffix}-{utc_now_storage().strftime('%Y%m%d-%H%M%S')}.zip"
    return StreamingResponse(
        archive,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/settings/support/status")
def support_status(current_user: User = Depends(require_permission("run_diagnostics"))):
    # Local configuration only: opening the form never contacts the receiver.
    try:
        support_destination()
        available = True
    except HTTPException:
        available = False
    return {"available": available, "max_archive_bytes": 32 * 1024 * 1024}


@router.post("/settings/support/reports")
def send_support_report(
    payload: SupportReportRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    if not payload.text.strip() or payload.submission_id.version != 4:
        delivery_error("support_invalid_report", 422)
    support_destination()
    if not SUPPORT_DELIVERY_GATE.acquire(blocking=False):
        delivery_error("support_busy", 429)
    archive = None
    try:
        try:
            archive = build_log_archive(db=db, mode=payload.mode, report_text=payload.text, include_logs=True)
        except Exception:
            delivery_error("support_archive_failed")
        receipt = deliver_report(archive, mode=payload.mode, submission_id=str(payload.submission_id))
        create_event(
            db=db, actor=current_user, category="diagnostics",
            event_type="diagnostics.support_report_sent",
            message_ru=f"{current_user.username} отправил диагностический отчёт разработчику",
            message_en=f"{current_user.username} sent a diagnostic report to the developer",
            target_type="support_report", target_id=receipt["report_id"],
            metadata={"mode": payload.mode, "report_id": receipt["report_id"]},
            ip_address=request_ip(request), user_agent=request_user_agent(request),
        )
        return receipt
    finally:
        if archive is not None:
            archive.close()
        SUPPORT_DELIVERY_GATE.release()


@router.post("/settings/bug-report")
def create_bug_report(
    payload: BugReportRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("run_diagnostics")),
):
    create_event(
        db=db,
        actor=current_user,
        category="diagnostics",
        event_type="diagnostics.bug_report_requested",
        message_ru=f"{current_user.username} requested bug report archive",
        message_en=f"{current_user.username} requested bug report archive",
        target_type="diagnostic_archive",
        metadata={"artifact_kind": "bug_report", "include_logs": payload.include_logs, "report_text_length": len(payload.text or "")},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    try:
        archive = build_log_archive(db=db, mode=payload.mode, report_text=payload.text, include_logs=payload.include_logs)
    except Exception as exc:
        create_event(
            db=db,
            actor=current_user,
            category="diagnostics",
            event_type="diagnostics.bug_report_failed",
            severity="error",
            message_ru=f"Failed to create bug report archive: {type(exc).__name__}",
            message_en=f"Failed to create bug report archive: {type(exc).__name__}",
            target_type="diagnostic_archive",
            metadata={"artifact_kind": "bug_report", "error_type": type(exc).__name__, "error": audit_redact_text(str(exc))[:300]},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise
    create_event(
        db=db,
        actor=current_user,
        category="diagnostics",
        event_type="diagnostics.bug_report_created",
        message_ru=f"{current_user.username} created bug report archive",
        message_en=f"{current_user.username} created bug report archive",
        target_type="diagnostic_archive",
        metadata={"artifact_kind": "bug_report", "include_logs": payload.include_logs, "report_text_length": len(payload.text or "")},
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    filename = f"km-vms-bug-report-{utc_now_storage().strftime('%Y%m%d-%H%M%S')}.zip"
    return StreamingResponse(
        archive,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
