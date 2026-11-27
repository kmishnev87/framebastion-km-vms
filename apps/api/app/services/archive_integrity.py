from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import stat as stat_module
import subprocess
from app.services.media_process import media_process
import threading
import time
import uuid
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import String, and_, cast, exists, func, literal, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, aliased

from app.core.permissions import user_has_permission
from app.core.sanitization import redact_text
from app.db.session import SessionLocal
from app.models.archive_integrity import (
    ArchiveIntegrityDirectoryWork,
    ArchiveIntegrityFinding,
    ArchiveIntegrityRemediationItem,
    ArchiveIntegrityRemediationPlan,
    ArchiveIntegrityScan,
    RecorderFileReceipt,
)
from app.models.audit_event import AuditEvent
from app.models.recording import ArchiveRoot, RecordingJob, RecordingSegment
from app.models.storage_operation import StorageOperation
from app.services.archive_worker_wake import integrity_wake, wait_for_work
from app.services.audit_log import create_event
from app.services.timezone_contract import utc_now_storage
from app.services.recording_storage import (
    KMVMS_RECORDINGS_NAMESPACE,
    VIDEO_EXTENSIONS,
    archive_root_runtime_access_state,
    archive_root_runtime_path,
    safe_resolve_relative_for_root,
    segment_has_resolved_archive_root,
)
from app.services.storage_operation_conflicts import (
    CoordinatorLeaseSession,
    StorageOperationConflict,
    operation_instance_id,
    reclaim_operation_with_conflicts,
)
from app.services.storage_operations_foundation import (
    OperationHeartbeatController,
    StorageOperationContractError,
    StorageOperationLeaseLost,
    TERMINAL_OPERATION_STATUSES,
    WorkerLeaseHandle,
    acquire_worker_lease,
    actor_identity,
    create_operation,
    database_now,
    ensure_operation_terminal_audit,
    finish_operation,
    heartbeat_operation,
    public_operation_summary,
    release_worker_lease,
    renew_worker_lease,
    request_fingerprint,
    request_operation_cancel,
    stage_operation_terminal,
)


SCAN_OPERATION_TYPE = "integrity_scan"
SCAN_ACTIVE_SLOT = "global"
SCAN_WORKER_KEY = "archive-integrity-scan"
SCAN_WORKER_LEASE_SECONDS = 180
SCAN_OPERATION_LEASE_SECONDS = 180
SCAN_POLL_SECONDS = 1.0
METADATA_PAGE_SIZE = 20
DIRECTORY_COMMIT_SLICE = 64
FINDING_PAGE_MAX = 100
FINDING_PAGE_DEFAULT = 50
RECENT_WRITE_WINDOW = timedelta(minutes=15)
ORPHAN_MIN_AGE = timedelta(minutes=15)
ORPHAN_OBSERVATION_GRACE = timedelta(minutes=15)
SCAN_HISTORY_DAYS = 30
SCAN_HISTORY_MAX_ROWS = 100
SCAN_CLEANUP_BATCH = 20
REMEDIATION_PLAN_COORDINATOR_KEY = "archive-integrity-plan-transition"
REMEDIATION_PLAN_COORDINATOR_LEASE_SECONDS = 30
REMEDIATION_PLAN_COORDINATOR_WAIT_SECONDS = 2.0
MEDIA_PROBE_TIMEOUT_SECONDS = 5
FINGERPRINT_CHUNK_BYTES = 64 * 1024
ACTIVE_JOB_STATES = frozenset({"starting", "recording", "stopping", "restarting"})
ACTIVE_SEGMENT_STATES = frozenset({"starting", "writing", "stopping", "restarting"})
TERMINAL_SCAN_STATUSES = frozenset({"completed", "partial", "failed", "cancelled"})
ACTIVE_SCAN_STATUSES = frozenset({"queued", "running", "cancel_requested", "interrupted"})
TERMINAL_REMEDIATION_PLAN_STATES = frozenset({"completed", "partial", "blocked", "failed", "cancelled"})
REMEDIATION_ACTION_OPERATION_TYPES = {
    "retire_missing_recording": "integrity_catalog_retirement",
    "mark_stale_recording": "integrity_metadata_repair",
    "delete_unusable_recording": "integrity_recording_delete",
    "delete_proven_orphan": "orphan_file_cleanup",
}
REMEDIATION_ACTION_MUTATIONS = {
    "retire_missing_recording": "retire_missing_metadata",
    "mark_stale_recording": "mark_stale_nonplayable",
    "delete_unusable_recording": "delete_trusted_unusable_recording",
    "delete_proven_orphan": "delete_proven_orphan_file",
}
RESTORE_INVALIDATED_REASON = "archive_integrity_restore_invalidated"
RESTORE_INTEGRITY_OPERATION_TYPES = frozenset(
    {
        "integrity_review_batch",
        "integrity_review_item",
        "integrity_review_decision",
        SCAN_OPERATION_TYPE,
        "integrity_plan_prepare",
        *REMEDIATION_ACTION_OPERATION_TYPES.values(),
    }
)
RESTORE_INVALIDATION_ITEM_TERMINAL_STATES = frozenset(
    {"completed", "partial", "blocked", "failed", "cancelled"}
)


CATEGORY_CONTRACT: dict[str, dict[str, Any]] = {
    "missing_file": {
        "severity": "error",
        "impact": "recording_unavailable",
        "action": "retire_missing_recording",
        "permission": "delete_recordings",
        "confirmation": "destructive_catalog",
    },
    "zero_size_file": {
        "severity": "error",
        "impact": "recording_unplayable",
        "action": "delete_unusable_recording",
        "permission": "delete_recordings",
        "confirmation": "destructive_media",
    },
    "corrupted_file": {
        "severity": "error",
        "impact": "recording_unplayable",
        "action": "delete_unusable_recording",
        "permission": "delete_recordings",
        "confirmation": "destructive_media",
    },
    "stale_writing_segment": {
        "severity": "warning",
        "impact": "recording_state_unconfirmed",
        "action": "delete_unusable_recording",
        "permission": "delete_recordings",
        "confirmation": "destructive_media",
    },
    "partial_file": {
        "severity": "info",
        "impact": "recording_incomplete",
        "action": "delete_unusable_recording",
        "permission": "delete_recordings",
        "confirmation": "destructive_media",
    },
    "orphan_file": {
        "severity": "warning",
        "impact": "unindexed_storage_usage",
        "action": "delete_proven_orphan",
        "permission": "delete_recordings",
        "confirmation": "destructive_media",
    },
    "pre_metadata_km_vms_file": {
        "severity": "warning",
        "impact": "unindexed_storage_usage",
        "no_action": "legacy_file_review_required",
    },
    "legacy_archive_file": {
        "severity": "warning",
        "impact": "unindexed_storage_usage",
        "no_action": "legacy_file_review_required",
    },
    "foreign_file": {
        "severity": "info",
        "impact": "outside_product_ownership",
        "no_action": "foreign_file_not_managed",
    },
    "unknown_file": {
        "severity": "warning",
        "impact": "ownership_unknown",
        "no_action": "unknown_file_review_required",
    },
    "invalid_path": {
        "severity": "error",
        "impact": "recording_unavailable",
        "no_action": "contact_support_with_diagnostics",
    },
    "path_outside_storage": {
        "severity": "error",
        "impact": "recording_unavailable",
        "no_action": "contact_support_with_diagnostics",
    },
    "unreadable_file": {
        "severity": "error",
        "impact": "recording_unavailable",
        "no_action": "restore_archive_access",
    },
    "storage_unavailable": {
        "severity": "error",
        "impact": "archive_root_unavailable",
        "no_action": "restore_archive_access",
    },
    "root_unresolved": {
        "severity": "error",
        "impact": "recording_location_unknown",
        "no_action": "restore_archive_root_mapping",
    },
    "probe_unavailable": {
        "severity": "warning",
        "impact": "integrity_not_fully_checked",
        "no_action": "retry_integrity_check",
    },
    "ownership_untrusted": {
        "severity": "warning",
        "impact": "ownership_unknown",
        "no_action": "contact_support_with_diagnostics",
    },
}


_worker_stop = threading.Event()
_worker_thread: threading.Thread | None = None
_worker_lock = threading.Lock()


def _utcnow() -> datetime:
    return datetime.utcnow()


def _sha256_json(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _normalize_relative(value: str | None) -> str | None:
    raw = str(value or "").replace("\\", "/").lstrip("/")
    if not raw or len(raw) > 1024:
        return None
    parts = PurePosixPath(raw).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        return None
    return "/".join(parts)


def _root_snapshot_key(root: ArchiveRoot) -> str:
    return _sha256_json(
        {
            "id": str(root.id),
            "root_path": str(root.root_path or ""),
            "namespace": str(root.storage_namespace or KMVMS_RECORDINGS_NAMESPACE),
            "physical_identity": str(root.physical_identity or ""),
            "retired_at": root.retired_at.isoformat() if root.retired_at else None,
        }
    )


def _root_access_identity(root: ArchiveRoot, access: dict[str, Any]) -> str | None:
    if access.get("read_access_state") != "available":
        return None
    try:
        root_stat = archive_root_runtime_path(root).stat()
        namespace = archive_root_runtime_path(root) / str(root.storage_namespace or KMVMS_RECORDINGS_NAMESPACE)
        namespace_stat = namespace.stat()
    except OSError:
        return None
    return _sha256_json(
        {
            "root_key": _root_snapshot_key(root),
            "root_device": int(root_stat.st_dev),
            "root_inode": int(root_stat.st_ino),
            "namespace_device": int(namespace_stat.st_dev),
            "namespace_inode": int(namespace_stat.st_ino),
            "physical_identity": str(root.physical_identity or ""),
        }
    )


def _root_public_snapshot(root: ArchiveRoot, access: dict[str, Any]) -> dict[str, Any]:
    return {
        "root_id": str(root.id),
        "label": str(root.label or "Archive"),
        "is_active": bool(root.is_active),
        "physical_identity": str(root.physical_identity or ""),
        "snapshot_key": _root_snapshot_key(root),
        "access_identity": _root_access_identity(root, access),
        "readable": access.get("read_access_state") == "available",
        "problem": str(access.get("problem") or "")[:96] or None,
    }


def _scan_roots(db: Session) -> tuple[list[ArchiveRoot], list[dict[str, Any]]]:
    roots = (
        db.query(ArchiveRoot)
        .filter(ArchiveRoot.retired_at.is_(None))
        .order_by(ArchiveRoot.is_active.desc(), ArchiveRoot.created_at.asc(), ArchiveRoot.id.asc())
        .all()
    )
    snapshots = [_root_public_snapshot(root, archive_root_runtime_access_state(root)) for root in roots]
    return roots, snapshots


def _scan_identity(scan_id: str) -> dict[str, str]:
    return {"scan_id": str(scan_id), "scope": "all_configured_archive_roots"}


def _scan_id_for_operation(db: Session, operation_id: str) -> ArchiveIntegrityScan | None:
    return db.query(ArchiveIntegrityScan).filter(ArchiveIntegrityScan.operation_id == str(operation_id)).first()


def _active_scan(db: Session) -> ArchiveIntegrityScan | None:
    return (
        db.query(ArchiveIntegrityScan)
        .filter(ArchiveIntegrityScan.active_slot == SCAN_ACTIVE_SLOT)
        .order_by(ArchiveIntegrityScan.created_at.asc())
        .first()
    )


def invalidate_integrity_truth_after_restore(
    db: Session,
    *,
    restore_operation_id: str,
    final_db_outcome: str,
) -> dict[str, Any]:
    """Make integrity truth restored with a DB snapshot non-executable.

    This deliberately performs DB-only convergence. Archive roots are not read
    here because the restore executor does not own their runtime mounts.
    """

    operation_id = str(restore_operation_id or "").strip().lower()
    outcome = str(final_db_outcome or "").strip().lower()
    if not operation_id.startswith("restore-") or len(operation_id) != 40:
        raise StorageOperationContractError("archive_integrity_restore_identity_invalid")
    if outcome not in {"source", "rollback"}:
        raise StorageOperationContractError("archive_integrity_restore_outcome_invalid")

    now = database_now(db)
    scans = db.query(ArchiveIntegrityScan).all()
    active_scan_ids: set[str] = set()
    for scan in scans:
        was_active = bool(scan.active_slot) or str(scan.status) in ACTIVE_SCAN_STATUSES
        if was_active:
            active_scan_ids.add(str(scan.id))
            scan.status = "failed"
            scan.phase = "failed"
            scan.finished_at = now
        scan.is_stale = True
        scan.active_slot = None
        scan.cancel_requested = False
        scan.reason_code = RESTORE_INVALIDATED_REASON
        scan.retry_mode = "new_scan"
        scan.next_action = "retry_integrity_scan"
        scan.heartbeat_at = now
        scan.updated_at = now
        db.add(scan)

    findings = (
        db.query(ArchiveIntegrityFinding)
        .filter(ArchiveIntegrityFinding.is_active.is_(True))
        .all()
    )
    for finding in findings:
        finding.is_active = False
        finding.state = "superseded"
        finding.resolved_at = now
        finding.retry_mode = "new_scan"
        finding.next_action = "retry_integrity_scan"
        finding.updated_at = now
        db.add(finding)

    directory_work = (
        db.query(ArchiveIntegrityDirectoryWork)
        .filter(
            ArchiveIntegrityDirectoryWork.status.in_(
                ("queued", "claimed", "interrupted")
            )
        )
        .all()
    )
    for work in directory_work:
        work.status = "failed"
        work.reason_code = RESTORE_INVALIDATED_REASON
        work.owner_instance_id = None
        work.lease_expires_at = None
        work.heartbeat_at = now
        work.completed_at = now
        work.updated_at = now
        db.add(work)

    plans = (
        db.query(ArchiveIntegrityRemediationPlan)
        .filter(
            ArchiveIntegrityRemediationPlan.state.notin_(
                tuple(TERMINAL_REMEDIATION_PLAN_STATES)
            )
        )
        .all()
    )
    plan_ids = {str(plan.id) for plan in plans}
    for plan in plans:
        plan.state = "blocked"
        plan.reason_code = RESTORE_INVALIDATED_REASON
        plan.retry_mode = "new_scan"
        plan.next_action = "create_new_integrity_scan"
        plan.result_summary = {
            "status": "blocked",
            "reason_code": RESTORE_INVALIDATED_REASON,
        }
        plan.finished_at = now
        plan.updated_at = now
        db.add(plan)

    items: list[ArchiveIntegrityRemediationItem] = []
    if plan_ids:
        items = (
            db.query(ArchiveIntegrityRemediationItem)
            .filter(
                ArchiveIntegrityRemediationItem.plan_id.in_(tuple(plan_ids)),
                ArchiveIntegrityRemediationItem.state.notin_(
                    tuple(RESTORE_INVALIDATION_ITEM_TERMINAL_STATES)
                ),
            )
            .all()
        )
        for item in items:
            item.state = "blocked"
            item.result_code = RESTORE_INVALIDATED_REASON
            item.updated_at = now
            db.add(item)

    operations = (
        db.query(StorageOperation)
        .filter(
            StorageOperation.operation_type.in_(
                tuple(RESTORE_INTEGRITY_OPERATION_TYPES)
            ),
            StorageOperation.status.notin_(tuple(TERMINAL_OPERATION_STATUSES)),
        )
        .all()
    )
    for operation in operations:
        operation.status = "failed"
        operation.progress = {
            **dict(operation.progress or {}),
            "phase": "restore_invalidated",
        }
        operation.result = {
            "status": "failed",
            "reason_code": RESTORE_INVALIDATED_REASON,
            "final_db_outcome": outcome,
        }
        operation.reason_code = RESTORE_INVALIDATED_REASON
        operation.next_action = "create_new_integrity_scan"
        operation.retry_mode = "new_scan"
        operation.cancel_allowed = False
        operation.retry_allowed = False
        operation.owner_token_hash = None
        operation.owner_instance_id = None
        operation.lease_expires_at = None
        operation.fencing_token = int(operation.fencing_token or 0) + 1
        operation.revision = int(operation.revision or 0) + 1
        operation.heartbeat_at = now
        operation.finished_at = now
        operation.updated_at = now
        db.add(operation)

    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {
        "status": "invalidated",
        "final_db_outcome": outcome,
        "scan_count": len(scans),
        "active_scan_count": len(active_scan_ids),
        "finding_count": len(findings),
        "directory_work_count": len(directory_work),
        "plan_count": len(plans),
        "item_count": len(items),
        "operation_count": len(operations),
        "archive_roots_read": False,
    }


def start_integrity_scan(db: Session, *, actor: Any, idempotency_key: str | None = None) -> dict[str, Any]:
    actor_kind, actor_key, actor_user_id, _system_owner = actor_identity(actor)
    requested_key = str(idempotency_key or "").strip().lower()
    if requested_key:
        existing_operation = (
            db.query(StorageOperation)
            .filter(
                StorageOperation.actor_key == actor_key,
                StorageOperation.operation_type == SCAN_OPERATION_TYPE,
                StorageOperation.idempotency_key == requested_key,
            )
            .first()
        )
        if existing_operation is not None:
            existing_scan = _scan_id_for_operation(db, str(existing_operation.id))
            if existing_scan is not None:
                return public_scan(db, existing_scan, replayed=True)

    current = _active_scan(db)
    if current is not None:
        return public_scan(db, current, replayed=True, coalesced=True)

    scan_id = str(uuid.uuid4())
    operation_id = f"integrity-scan-{uuid.uuid4().hex}"
    idempotency = requested_key or hashlib.sha256(scan_id.encode("ascii")).hexdigest()
    operation = create_operation(
        db,
        operation_type=SCAN_OPERATION_TYPE,
        scope={"global": True},
        request_identity=_scan_identity(scan_id),
        actor=actor,
        operation_id=operation_id,
        idempotency_key=idempotency,
        cancel_allowed=True,
        initial_progress={
            "scan_id": scan_id,
            "phase": "queued",
            "checked_count": 0,
            "found_count": 0,
            "failed_count": 0,
        },
    )
    if operation.get("state") == "terminal":
        replay = _scan_id_for_operation(db, operation_id)
        if replay is None:
            raise StorageOperationContractError("integrity_scan_replay_missing")
        return public_scan(db, replay, replayed=True)

    roots, snapshots = _scan_roots(db)
    high_watermark = int(db.query(func.coalesce(func.max(RecordingSegment.id), 0)).scalar() or 0)
    now = database_now(db)
    scan = ArchiveIntegrityScan(
        id=scan_id,
        operation_id=operation_id,
        actor_user_id=actor_user_id,
        actor_key=actor_key,
        active_slot=SCAN_ACTIVE_SLOT,
        status="queued",
        phase="metadata",
        root_snapshot=snapshots,
        root_snapshot_hash=_sha256_json(snapshots),
        segment_high_watermark=high_watermark,
        scan_cutoff_at=now,
        planned_count=int(
            db.query(RecordingSegment)
            .filter(
                RecordingSegment.id <= high_watermark,
                RecordingSegment.deleted_at.is_(None),
                RecordingSegment.status != "deleted",
            )
            .count()
        ),
        expires_at=now + timedelta(days=SCAN_HISTORY_DAYS),
    )
    db.add(scan)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        try:
            request_operation_cancel(db, operation_id, actor=actor)
        except Exception:
            db.rollback()
        current = _active_scan(db)
        if current is None:
            raise
        return public_scan(db, current, replayed=True, coalesced=True)

    for root, snapshot in zip(roots, snapshots):
        if snapshot["readable"]:
            namespace = _normalize_relative(str(root.storage_namespace or KMVMS_RECORDINGS_NAMESPACE))
            if namespace:
                db.add(
                    ArchiveIntegrityDirectoryWork(
                        id=str(uuid.uuid4()),
                        scan_id=scan.id,
                        root_id=str(root.id),
                        root_snapshot_key=str(snapshot["snapshot_key"]),
                        physical_identity=str(root.physical_identity or "") or None,
                        relative_directory=namespace,
                        status="queued",
                    )
                )
        else:
            _upsert_file_finding(
                db,
                scan=scan,
                root=root,
                category="storage_unavailable",
                stable_object_key=f"root:{snapshot['snapshot_key']}",
                relative_ref=None,
                display_name=str(root.label or "Archive"),
                observed_facts={
                    "root_snapshot_key": snapshot["snapshot_key"],
                    "access_identity": None,
                    "problem_key": snapshot.get("problem") or "archive_root_unavailable",
                },
                finding_scope="root",
            )
            scan.failed_count += 1
    db.add(scan)
    db.commit()
    create_event(
        db=db,
        actor=actor,
        category="storage",
        event_type="archive_integrity.scan_queued",
        severity="info",
        message_ru="Archive integrity scan queued",
        message_en="Archive integrity scan queued",
        target_type="archive_integrity_scan",
        target_id=scan.id,
        metadata={"root_count": len(snapshots), "segment_high_watermark": high_watermark},
    )
    return public_scan(db, scan)


def _finding_contract(category: str) -> dict[str, Any]:
    return dict(
        CATEGORY_CONTRACT.get(
            category,
            {
                "severity": "warning",
                "impact": "integrity_review_required",
                "no_action": "contact_support_with_diagnostics",
            },
        )
    )


def _apply_contract(finding: ArchiveIntegrityFinding, category: str, *, orphan_actionable: bool = True) -> None:
    contract = _finding_contract(category)
    finding.severity = str(contract["severity"])
    finding.impact_key = str(contract["impact"])
    action = contract.get("action")
    if category == "orphan_file" and not orphan_actionable:
        action = None
        finding.no_action_reason = "orphan_observation_grace_required"
    else:
        finding.no_action_reason = str(contract.get("no_action") or "") or None
    finding.action_key = str(action) if action else None
    finding.required_permission = str(contract.get("permission") or "") or None
    finding.confirmation_level = str(contract.get("confirmation") or "") or None
    finding.retry_mode = "new_scan" if category in {"storage_unavailable", "root_unresolved", "probe_unavailable"} else None
    finding.next_action = finding.action_key or finding.no_action_reason


def _metadata_version(segment: RecordingSegment) -> str:
    return _sha256_json(
        {
            "id": int(segment.id),
            "status": str(segment.status or ""),
            "root": str(segment.archive_root_id or ""),
            "relative": str(segment.relative_path or ""),
            "updated_at": segment.updated_at.isoformat() if segment.updated_at else None,
            "deleted_at": segment.deleted_at.isoformat() if segment.deleted_at else None,
            "size": int(segment.size_bytes or 0),
        }
    )


def _upsert_metadata_finding(
    db: Session,
    *,
    scan: ArchiveIntegrityScan,
    segment: RecordingSegment,
    root: ArchiveRoot | None,
    category: str,
    relative_ref: str | None,
    observed_facts: dict[str, Any],
) -> ArchiveIntegrityFinding:
    finding = (
        db.query(ArchiveIntegrityFinding)
        .filter(
            ArchiveIntegrityFinding.scan_id == scan.id,
            ArchiveIntegrityFinding.segment_id == int(segment.id),
            ArchiveIntegrityFinding.is_active.is_(True),
        )
        .first()
    )
    if finding is None:
        finding = ArchiveIntegrityFinding(
            id=str(uuid.uuid4()),
            scan_id=scan.id,
            finding_scope="metadata",
            category=category,
            severity="warning",
            impact_key="integrity_review_required",
            segment_id=int(segment.id),
            root_id=str(root.id) if root else None,
            root_label_snapshot=str(root.label or "Archive") if root else None,
            physical_identity=str(root.physical_identity or "") or None if root else None,
            camera_id=int(segment.camera_id) if segment.camera_id is not None else None,
            camera_name_snapshot=str(segment.camera_name_snapshot or segment.camera_folder_snapshot or "Camera"),
            relative_ref=relative_ref,
            display_name=Path(relative_ref).name if relative_ref else None,
            observed_facts=observed_facts,
            metadata_version=_metadata_version(segment),
            first_observed_scan_id=scan.id,
            first_observed_at=scan.scan_cutoff_at,
            last_observed_at=scan.scan_cutoff_at,
            observation_count=1,
        )
    else:
        finding.category = category
        finding.root_id = str(root.id) if root else None
        finding.root_label_snapshot = str(root.label or "Archive") if root else None
        finding.physical_identity = str(root.physical_identity or "") or None if root else None
        finding.relative_ref = relative_ref
        finding.display_name = Path(relative_ref).name if relative_ref else None
        finding.observed_facts = observed_facts
        finding.metadata_version = _metadata_version(segment)
        finding.last_observed_at = scan.scan_cutoff_at
    _apply_contract(finding, category)
    from app.services.archive_integrity_review import apply_saved_review
    apply_saved_review(db, finding)
    db.add(finding)
    return finding


def _upsert_file_finding(
    db: Session,
    *,
    scan: ArchiveIntegrityScan,
    root: ArchiveRoot,
    category: str,
    stable_object_key: str,
    relative_ref: str | None,
    display_name: str | None,
    observed_facts: dict[str, Any],
    finding_scope: str = "file",
    observation_count: int = 1,
    first_observed_scan_id: str | None = None,
    first_observed_at: datetime | None = None,
) -> ArchiveIntegrityFinding:
    finding = (
        db.query(ArchiveIntegrityFinding)
        .filter(
            ArchiveIntegrityFinding.scan_id == scan.id,
            ArchiveIntegrityFinding.root_id == str(root.id),
            ArchiveIntegrityFinding.stable_object_key == stable_object_key,
            ArchiveIntegrityFinding.segment_id.is_(None),
            ArchiveIntegrityFinding.is_active.is_(True),
        )
        .first()
    )
    if finding is None:
        finding = ArchiveIntegrityFinding(
            id=str(uuid.uuid4()),
            scan_id=scan.id,
            finding_scope=finding_scope,
            category=category,
            severity="warning",
            impact_key="integrity_review_required",
            root_id=str(root.id),
            root_label_snapshot=str(root.label or "Archive"),
            physical_identity=str(root.physical_identity or "") or None,
            stable_object_key=stable_object_key,
            relative_ref=relative_ref,
            display_name=display_name,
            observed_facts=observed_facts,
            first_observed_scan_id=first_observed_scan_id or scan.id,
            first_observed_at=first_observed_at or scan.scan_cutoff_at,
            last_observed_at=scan.scan_cutoff_at,
            observation_count=max(1, int(observation_count)),
        )
    else:
        finding.category = category
        finding.finding_scope = finding_scope
        finding.relative_ref = relative_ref
        finding.display_name = display_name
        finding.observed_facts = observed_facts
        finding.last_observed_at = scan.scan_cutoff_at
        finding.observation_count = max(int(finding.observation_count or 1), int(observation_count))
    orphan_actionable = bool(
        category == "orphan_file"
        and finding.observation_count >= 2
        and finding.first_observed_at
        and scan.scan_cutoff_at - finding.first_observed_at >= ORPHAN_OBSERVATION_GRACE
        and bool(observed_facts.get("receipt_verified"))
    )
    _apply_contract(finding, category, orphan_actionable=orphan_actionable)
    from app.services.archive_integrity_review import apply_saved_review
    apply_saved_review(db, finding)
    db.add(finding)
    return finding


def _bounded_fingerprint(path: Path, stat_result: os.stat_result) -> str:
    digest = hashlib.sha256()
    digest.update(f"v1:{int(stat_result.st_size)}:{int(stat_result.st_mtime_ns)}".encode("ascii"))
    with path.open("rb") as handle:
        digest.update(handle.read(FINGERPRINT_CHUNK_BYTES))
        if stat_result.st_size > FINGERPRINT_CHUNK_BYTES:
            handle.seek(max(0, int(stat_result.st_size) - FINGERPRINT_CHUNK_BYTES))
            digest.update(handle.read(FINGERPRINT_CHUNK_BYTES))
    return digest.hexdigest()


def _stable_object_key(root_id: str, relative_ref: str, stat_result: os.stat_result) -> str:
    if int(stat_result.st_ino or 0) > 0:
        identity = f"v1:{root_id}:{int(stat_result.st_dev)}:{int(stat_result.st_ino)}"
    else:
        identity = f"v1:{root_id}:{relative_ref}:{int(stat_result.st_size)}:{int(stat_result.st_mtime_ns)}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _safe_probe(path: Path) -> tuple[bool | None, str, float | None]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None, "probe_unavailable", None
    try:
        argv, options = media_process([ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)], read_paths=(path,))
        result = subprocess.run(
            argv, **options,
            capture_output=True,
            check=False,
            text=True,
            timeout=MEDIA_PROBE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return None, "probe_timeout", None
    except OSError:
        return None, "probe_unavailable", None
    if result.returncode != 0:
        return False, "probe_failed", None
    try:
        duration = float(json.loads(result.stdout or "{}")["format"]["duration"])
    except (ValueError, TypeError, KeyError, OverflowError):
        return False, "probe_failed", None
    if not math.isfinite(duration) or duration <= 0:
        return False, "probe_failed", None
    return True, "probe_ok", duration


def _same_file_facts(left: os.stat_result, right: os.stat_result) -> bool:
    return bool(
        stat_module.S_ISREG(right.st_mode)
        and not stat_module.S_ISLNK(right.st_mode)
        and int(left.st_dev) == int(right.st_dev)
        and int(left.st_ino) == int(right.st_ino)
        and int(left.st_size) == int(right.st_size)
        and int(left.st_mtime_ns) == int(right.st_mtime_ns)
    )


def _file_within_recent_write_window(
    stat_result: os.stat_result,
    *,
    current_time_ns: int | None = None,
) -> bool:
    """Fail closed while the actual file is inside the recorder safety window."""
    try:
        now_ns = time.time_ns() if current_time_ns is None else int(current_time_ns)
        file_mtime_ns = int(stat_result.st_mtime_ns)
        window_ns = int(RECENT_WRITE_WINDOW.total_seconds() * 1_000_000_000)
    except (AttributeError, OSError, OverflowError, TypeError, ValueError):
        return True
    age_ns = now_ns - file_mtime_ns
    return age_ns < 0 or age_ns < window_ns


def _receipt_object_identity(root_id: str, relative_ref: str, stat_result: os.stat_result) -> str:
    canonical = ":".join(
        (
            "v1",
            str(root_id),
            str(relative_ref),
            str(int(stat_result.st_dev)),
            str(int(stat_result.st_ino)),
        )
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _segment_format_metadata(path: Path) -> dict[str, str]:
    suffix = path.suffix.lower()
    if suffix == ".mp4":
        return {"container_format": "mp4", "file_extension": ".mp4", "mime_type": "video/mp4"}
    if suffix == ".mkv":
        return {"container_format": "mkv", "file_extension": ".mkv", "mime_type": "video/x-matroska"}
    return {
        "container_format": suffix.lstrip(".") or "unknown",
        "file_extension": suffix,
        "mime_type": "application/octet-stream",
    }


def _update_converged_receipt(
    db: Session,
    receipt: RecorderFileReceipt,
    *,
    root: ArchiveRoot,
    segment: RecordingSegment,
    relative_ref: str,
    stat_result: os.stat_result,
    fingerprint: str,
    finalized_at: datetime,
) -> None:
    receipt.job_id = segment.job_id
    receipt.camera_id = int(segment.camera_id)
    receipt.root_id = str(root.id)
    receipt.physical_identity = str(root.physical_identity or "") or None
    receipt.relative_path = relative_ref
    receipt.state = "finalized"
    receipt.object_identity = _receipt_object_identity(str(root.id), relative_ref, stat_result)
    receipt.device_id = str(int(stat_result.st_dev))
    receipt.inode = str(int(stat_result.st_ino))
    receipt.size_bytes = int(stat_result.st_size)
    receipt.mtime_ns = int(stat_result.st_mtime_ns)
    receipt.content_fingerprint = fingerprint
    receipt.finalized_at = finalized_at
    receipt.updated_at = finalized_at
    db.add(receipt)


def _advance_converged_retention_signal(db: Session) -> None:
    from app.services.retention_automation import advance_retention_signal

    advance_retention_signal(db, commit=False)


def _converge_stale_segment(
    db: Session,
    *,
    cutoff_utc: datetime,
    segment: RecordingSegment,
    root: ArchiveRoot,
    relative_ref: str,
    target: Path,
    initial_stat: os.stat_result,
) -> tuple[str, str]:
    if _file_within_recent_write_window(initial_stat):
        return ("changing", "file_recent")
    probe_ok, probe_status, duration = _safe_probe(target)
    if probe_ok is not True:
        return ("unresolved", probe_status)
    if duration is None:
        return ("unresolved", "probe_failed")
    try:
        observed_stat = target.lstat()
        if not _same_file_facts(initial_stat, observed_stat):
            return ("changing", "file_changed_during_probe")
        fingerprint = _bounded_fingerprint(target, observed_stat)
    except OSError:
        return ("unresolved", "file_revalidation_failed")

    try:
        with db.begin_nested():
            locked = (
                db.query(RecordingSegment)
                .filter(RecordingSegment.id == int(segment.id))
                .with_for_update()
                .one_or_none()
            )
            if (
                locked is None
                or locked.ownership != "KM VMS"
                or locked.source != "recorder"
                or str(locked.status or "") not in {"writing", "stale_writing"}
                or locked.deleted_at is not None
                or str(locked.archive_root_id or "") != str(root.id)
                or _normalize_relative(locked.relative_path) != relative_ref
                or _segment_recent(locked, cutoff_utc)
            ):
                return ("changing", "segment_changed_before_finalize")
            if str(locked.status or "") == "writing" and locked.job_id and (
                db.query(RecordingJob.id)
                .filter(
                    RecordingJob.id == str(locked.job_id),
                    RecordingJob.state.in_(tuple(ACTIVE_JOB_STATES)),
                )
                .first()
                is not None
            ):
                return ("changing", "writer_active")

            final_stat = target.lstat()
            if not _same_file_facts(observed_stat, final_stat):
                return ("changing", "file_changed_before_finalize")
            final_fingerprint = _bounded_fingerprint(target, final_stat)
            if final_fingerprint != fingerprint:
                return ("changing", "file_content_changed_before_finalize")

            receipts = (
                db.query(RecorderFileReceipt)
                .filter(RecorderFileReceipt.segment_id == int(locked.id))
                .with_for_update()
                .limit(2)
                .all()
            )
            expected_object_identity = _receipt_object_identity(str(root.id), relative_ref, final_stat)
            if len(receipts) != 1:
                return ("unresolved", "exact_receipt_missing_or_ambiguous")
            receipt = receipts[0]
            if not (
                int(receipt.contract_version or 0) == 1
                and receipt.state == "writing"
                and str(receipt.root_id or "") == str(root.id)
                and str(receipt.physical_identity or "") == str(root.physical_identity or "")
                and str(receipt.relative_path or "") == relative_ref
                and str(receipt.object_identity or "") == expected_object_identity
            ):
                return ("unresolved", "exact_receipt_mismatch")

            now = utc_now_storage()
            if _file_within_recent_write_window(final_stat):
                return ("changing", "file_recent_before_finalize")
            metadata = _segment_format_metadata(target)
            locked.status = "finalized"
            locked.ended_at = locked.started_at + timedelta(seconds=duration)
            locked.finalized_at = now
            locked.duration_sec = max(1, math.ceil(duration))
            locked.size_bytes = int(final_stat.st_size)
            locked.error_message = None
            locked.storage_namespace = locked.storage_namespace or KMVMS_RECORDINGS_NAMESPACE
            locked.container_format = metadata["container_format"]
            locked.file_extension = metadata["file_extension"]
            locked.mime_type = metadata["mime_type"]
            locked.integrity_status = "ok_owned_finalized"
            locked.integrity_error = None
            locked.last_integrity_check_at = now
            locked.file_size_verified_at = now
            locked.file_mtime = datetime.fromtimestamp(final_stat.st_mtime, timezone.utc).replace(tzinfo=None)
            locked.content_probe_status = "probe_ok"
            locked.cleanup_candidate = False
            locked.cleanup_reason = None
            locked.reconciliation_status = "ok_owned_finalized"
            locked.reconciliation_checked_at = now
            locked.updated_at = now
            db.add(locked)
            _update_converged_receipt(
                db,
                receipt,
                root=root,
                segment=locked,
                relative_ref=relative_ref,
                stat_result=final_stat,
                fingerprint=final_fingerprint,
                finalized_at=now,
            )
            _advance_converged_retention_signal(db)
            db.flush()
    except Exception:
        return ("unresolved", "automatic_finalization_failed")
    return ("finalized", "finalized")


def _root_by_snapshot(db: Session, scan: ArchiveIntegrityScan) -> dict[str, tuple[ArchiveRoot, dict[str, Any], dict[str, Any]]]:
    result: dict[str, tuple[ArchiveRoot, dict[str, Any], dict[str, Any]]] = {}
    for snapshot in list(scan.root_snapshot or []):
        root_id = str(snapshot.get("root_id") or "")
        root = db.get(ArchiveRoot, root_id)
        if root is None:
            continue
        access = archive_root_runtime_access_state(root)
        result[root_id] = (root, dict(snapshot), access)
    return result


def _segment_recent(segment: RecordingSegment, cutoff_utc: datetime) -> bool:
    anchor = segment.updated_at or segment.finalized_at or segment.created_at or segment.started_at
    return bool(anchor and cutoff_utc - anchor < RECENT_WRITE_WINDOW)


def _active_jobs_for_page(db: Session, rows: list[RecordingSegment]) -> set[str]:
    ids = sorted({str(row.job_id) for row in rows if row.job_id})
    if not ids:
        return set()
    return {
        str(value)
        for (value,) in db.query(RecordingJob.id)
        .filter(RecordingJob.id.in_(ids), RecordingJob.state.in_(tuple(ACTIVE_JOB_STATES)))
        .all()
    }


def _metadata_observed_facts(
    segment: RecordingSegment,
    *,
    root_snapshot: dict[str, Any] | None,
    access_identity: str | None,
    stat_result: os.stat_result | None = None,
    probe_status: str | None = None,
) -> dict[str, Any]:
    return {
        "segment_version": _metadata_version(segment),
        "root_snapshot_key": (root_snapshot or {}).get("snapshot_key"),
        "root_access_identity": access_identity,
        "status": str(segment.status or ""),
        "finalized_at": segment.finalized_at.isoformat() if segment.finalized_at else None,
        "updated_at": segment.updated_at.isoformat() if segment.updated_at else None,
        "size_bytes": int(stat_result.st_size) if stat_result else None,
        "device_id": str(int(stat_result.st_dev)) if stat_result else None,
        "inode": str(int(stat_result.st_ino)) if stat_result else None,
        "mtime_ns": int(stat_result.st_mtime_ns) if stat_result else None,
        "probe_status": probe_status,
    }


def _classify_metadata_page(
    db: Session,
    scan: ArchiveIntegrityScan,
    rows: list[RecordingSegment],
    heartbeat: OperationHeartbeatController,
) -> set[int]:
    from app.services.archive_integrity_review import _journal_timezone

    cutoff_utc = scan.scan_cutoff_at.replace(tzinfo=_journal_timezone(db)).astimezone(timezone.utc).replace(tzinfo=None)
    healthy_segments: set[int] = set()
    roots = _root_by_snapshot(db, scan)
    active_jobs = _active_jobs_for_page(db, rows)
    for index, segment in enumerate(rows, start=1):
        if index % 5 == 0:
            heartbeat.touch(force=True)
        scan.checked_count += 1
        if segment.ownership != "KM VMS" or segment.source != "recorder":
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=None,
                category="ownership_untrusted",
                relative_ref=_normalize_relative(segment.relative_path),
                observed_facts=_metadata_observed_facts(segment, root_snapshot=None, access_identity=None),
            )
            continue

        # A long-running job also owns many finalized files. Protect its actual
        # writing rows, not the entire history recorded by that job.
        is_active = bool(
            segment.job_id and str(segment.job_id) in active_jobs
            and str(segment.status or "") in ACTIVE_SEGMENT_STATES
        )
        if is_active or _segment_recent(segment, cutoff_utc):
            scan.checked_count -= 1
            scan.skipped_count = int(scan.skipped_count or 0) + 1
            continue

        if not segment_has_resolved_archive_root(segment) or not segment.archive_root_id:
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=None,
                category="root_unresolved",
                relative_ref=_normalize_relative(segment.relative_path),
                observed_facts=_metadata_observed_facts(segment, root_snapshot=None, access_identity=None),
            )
            continue

        root_entry = roots.get(str(segment.archive_root_id))
        if root_entry is None:
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=None,
                category="root_unresolved",
                relative_ref=_normalize_relative(segment.relative_path),
                observed_facts=_metadata_observed_facts(segment, root_snapshot=None, access_identity=None),
            )
            continue
        root, snapshot, access = root_entry
        if access.get("read_access_state") != "available":
            scan.checked_count -= 1
            scan.skipped_count = int(scan.skipped_count or 0) + 1
            continue

        relative_ref = _normalize_relative(segment.relative_path)
        if relative_ref is None:
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category="invalid_path",
                relative_ref=None,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                ),
            )
            continue
        if not (relative_ref == KMVMS_RECORDINGS_NAMESPACE or relative_ref.startswith(f"{KMVMS_RECORDINGS_NAMESPACE}/")):
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category="path_outside_storage",
                relative_ref=relative_ref,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                ),
            )
            continue
        try:
            target = safe_resolve_relative_for_root(relative_ref, root)
            target_stat = target.lstat()
        except FileNotFoundError:
            current_access = archive_root_runtime_access_state(root)
            current_identity = _root_access_identity(root, current_access)
            if (
                current_access.get("read_access_state") != "available"
                or current_identity != snapshot.get("access_identity")
                or _root_snapshot_key(root) != snapshot.get("snapshot_key")
            ):
                scan.is_stale = True
                scan.failed_count += 1
                continue
            try:
                target.lstat()
                continue
            except FileNotFoundError:
                pass
            except OSError:
                scan.failed_count += 1
                continue
            if _root_access_identity(root, archive_root_runtime_access_state(root)) != current_identity:
                scan.is_stale = True
                scan.failed_count += 1
                continue
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category="missing_file",
                relative_ref=relative_ref,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                ),
            )
            continue
        except ValueError:
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category="path_outside_storage",
                relative_ref=relative_ref,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                ),
            )
            continue
        except OSError:
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category="unreadable_file",
                relative_ref=relative_ref,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                ),
            )
            continue

        probe_status: str | None = None
        if stat_module.S_ISREG(target_stat.st_mode) and _file_within_recent_write_window(target_stat):
            scan.checked_count -= 1
            scan.skipped_count = int(scan.skipped_count or 0) + 1
            continue
        if stat_module.S_ISLNK(target_stat.st_mode) or not stat_module.S_ISREG(target_stat.st_mode):
            category = "invalid_path"
        elif not os.access(target, os.R_OK):
            category = "unreadable_file"
        elif int(target_stat.st_size) == 0:
            category = "zero_size_file"
        elif str(segment.status or "") in {"writing", "stale_writing"}:
            heartbeat.touch(force=True)
            convergence_state, probe_status = _converge_stale_segment(
                db,
                cutoff_utc=cutoff_utc,
                segment=segment,
                root=root,
                relative_ref=relative_ref,
                target=target,
                initial_stat=target_stat,
            )
            if convergence_state == "finalized":
                scan.checked_bytes += int(target_stat.st_size)
                healthy_segments.add(int(segment.id))
                continue
            if convergence_state == "changing":
                scan.checked_count -= 1
                scan.skipped_count = int(scan.skipped_count or 0) + 1
                continue
            category = "probe_unavailable" if probe_status in {"probe_timeout", "probe_unavailable"} else "stale_writing_segment"
        elif str(segment.status or "") == "finalized":
            heartbeat.touch(force=True)
            probe_ok, probe_status, _duration = _safe_probe(target)
            heartbeat.touch(force=True)
            if probe_ok is True:
                scan.checked_bytes += int(target_stat.st_size)
                healthy_segments.add(int(segment.id))
                continue
            category = "corrupted_file" if probe_ok is False else "probe_unavailable"
            if probe_ok is None:
                scan.failed_count += 1
            _upsert_metadata_finding(
                db,
                scan=scan,
                segment=segment,
                root=root,
                category=category,
                relative_ref=relative_ref,
                observed_facts=_metadata_observed_facts(
                    segment,
                    root_snapshot=snapshot,
                    access_identity=_root_access_identity(root, access),
                    stat_result=target_stat,
                    probe_status=probe_status,
                ),
            )
            scan.checked_bytes += int(target_stat.st_size)
            continue
        else:
            category = "partial_file"

        _upsert_metadata_finding(
            db,
            scan=scan,
            segment=segment,
            root=root,
            category=category,
            relative_ref=relative_ref,
            observed_facts=_metadata_observed_facts(
                segment,
                root_snapshot=snapshot,
                access_identity=_root_access_identity(root, access),
                stat_result=target_stat,
                probe_status=probe_status,
            ),
        )
        scan.checked_bytes += int(target_stat.st_size)
    return healthy_segments


def _previous_file_observation(
    db: Session,
    *,
    scan: ArchiveIntegrityScan,
    root_id: str,
    stable_object_key: str,
    category: str,
) -> ArchiveIntegrityFinding | None:
    return (
        db.query(ArchiveIntegrityFinding)
        .join(ArchiveIntegrityScan, ArchiveIntegrityScan.id == ArchiveIntegrityFinding.scan_id)
        .filter(
            ArchiveIntegrityFinding.scan_id != scan.id,
            ArchiveIntegrityFinding.root_id == root_id,
            ArchiveIntegrityFinding.stable_object_key == stable_object_key,
            ArchiveIntegrityFinding.category == category,
            ArchiveIntegrityFinding.is_active.is_(True),
            ArchiveIntegrityScan.status.in_(("completed", "partial")),
            ArchiveIntegrityScan.finished_at.isnot(None),
        )
        .order_by(
            ArchiveIntegrityScan.finished_at.desc(),
            ArchiveIntegrityScan.scan_cutoff_at.desc(),
            ArchiveIntegrityFinding.id.desc(),
        )
        .first()
    )


def _receipt_matches(
    receipt: RecorderFileReceipt,
    *,
    root: ArchiveRoot,
    relative_ref: str,
    stat_result: os.stat_result,
    fingerprint: str,
) -> bool:
    return bool(
        receipt.contract_version == 1
        and receipt.state == "finalized"
        and str(receipt.root_id) == str(root.id)
        and str(receipt.physical_identity or "") == str(root.physical_identity or "")
        and str(receipt.relative_path) == relative_ref
        and str(receipt.device_id or "") == str(int(stat_result.st_dev))
        and str(receipt.inode or "") == str(int(stat_result.st_ino))
        and int(receipt.size_bytes or 0) == int(stat_result.st_size)
        and int(receipt.mtime_ns or 0) == int(stat_result.st_mtime_ns)
        and str(receipt.content_fingerprint or "") == fingerprint
    )


def _classify_filesystem_entry(
    db: Session,
    *,
    scan: ArchiveIntegrityScan,
    root: ArchiveRoot,
    snapshot: dict[str, Any],
    path: Path,
    relative_ref: str,
    entry_stat: os.stat_result,
) -> None:
    stable_key = _stable_object_key(str(root.id), relative_ref, entry_stat)
    if stat_module.S_ISLNK(entry_stat.st_mode):
        _upsert_file_finding(
            db,
            scan=scan,
            root=root,
            category="invalid_path",
            stable_object_key=stable_key,
            relative_ref=relative_ref,
            display_name=Path(relative_ref).name,
            observed_facts={
                "root_snapshot_key": snapshot.get("snapshot_key"),
                "object_type": "symlink",
            },
        )
        return
    if not stat_module.S_ISREG(entry_stat.st_mode):
        return

    catalog_owner = (
        db.query(RecordingSegment.id, RecordingSegment.ownership, RecordingSegment.source)
        .filter(
            RecordingSegment.archive_root_id == str(root.id),
            RecordingSegment.relative_path == relative_ref,
            RecordingSegment.deleted_at.is_(None),
            RecordingSegment.status != "deleted",
            RecordingSegment.id <= scan.segment_high_watermark,
        )
        .order_by(RecordingSegment.id.asc())
        .first()
    )
    if catalog_owner is not None:
        # Metadata classification owns this physical reference, including the
        # review-only untrusted-ownership case. Filesystem traversal must not
        # publish a second active finding for the same catalog object.
        return

    if _file_within_recent_write_window(entry_stat):
        return
    age = timedelta(
        seconds=max(0.0, time.time() - float(entry_stat.st_mtime))
    )

    receipt = (
        db.query(RecorderFileReceipt)
        .filter(
            RecorderFileReceipt.root_id == str(root.id),
            RecorderFileReceipt.relative_path == relative_ref,
            RecorderFileReceipt.state == "finalized",
        )
        .order_by(RecorderFileReceipt.finalized_at.desc(), RecorderFileReceipt.id.desc())
        .first()
    )
    fingerprint: str | None = None
    receipt_verified = False
    if receipt is not None:
        try:
            fingerprint = _bounded_fingerprint(path, entry_stat)
            receipt_verified = _receipt_matches(
                receipt,
                root=root,
                relative_ref=relative_ref,
                stat_result=entry_stat,
                fingerprint=fingerprint,
            )
        except OSError:
            receipt_verified = False

    if receipt_verified:
        category = "orphan_file"
    elif Path(relative_ref).suffix.lower() in VIDEO_EXTENSIONS:
        category = "pre_metadata_km_vms_file"
    else:
        category = "unknown_file"

    previous = _previous_file_observation(
        db,
        scan=scan,
        root_id=str(root.id),
        stable_object_key=stable_key,
        category=category,
    )
    observation_count = int(previous.observation_count or 1) + 1 if previous else 1
    first_scan_id = previous.first_observed_scan_id if previous else scan.id
    first_at = previous.first_observed_at if previous else scan.scan_cutoff_at
    _upsert_file_finding(
        db,
        scan=scan,
        root=root,
        category=category,
        stable_object_key=stable_key,
        relative_ref=relative_ref,
        display_name=Path(relative_ref).name,
        observed_facts={
            "root_snapshot_key": snapshot.get("snapshot_key"),
            "root_access_identity": snapshot.get("access_identity"),
            "device_id": str(int(entry_stat.st_dev)),
            "inode": str(int(entry_stat.st_ino)),
            "size_bytes": int(entry_stat.st_size),
            "mtime_ns": int(entry_stat.st_mtime_ns),
            "fingerprint": fingerprint,
            "receipt_id": str(receipt.id) if receipt_verified and receipt else None,
            "receipt_verified": receipt_verified,
            "minimum_age_met": age >= ORPHAN_MIN_AGE,
        },
        observation_count=observation_count,
        first_observed_scan_id=first_scan_id,
        first_observed_at=first_at,
    )


def _process_metadata_unit(
    db: Session,
    scan: ArchiveIntegrityScan,
    heartbeat: OperationHeartbeatController,
) -> bool:
    rows = (
        db.query(RecordingSegment)
        .filter(
            RecordingSegment.id > int(scan.metadata_cursor or 0),
            RecordingSegment.id <= int(scan.segment_high_watermark or 0),
            RecordingSegment.deleted_at.is_(None),
            RecordingSegment.status != "deleted",
        )
        .order_by(RecordingSegment.id.asc())
        .limit(METADATA_PAGE_SIZE)
        .all()
    )
    if not rows:
        scan.phase = "filesystem"
        scan.updated_at = _utcnow()
        db.add(scan)
        db.commit()
        return False
    _classify_metadata_page(db, scan, rows, heartbeat)
    scan.metadata_cursor = int(rows[-1].id)
    scan.heartbeat_at = _utcnow()
    scan.updated_at = _utcnow()
    db.add(scan)
    db.commit()
    heartbeat_operation(
        db,
        heartbeat.handle,
        progress=_operation_progress(scan),
        lease_seconds=SCAN_OPERATION_LEASE_SECONDS,
    )
    return True


def _claim_directory(db: Session, scan: ArchiveIntegrityScan, owner_instance_id: str) -> ArchiveIntegrityDirectoryWork | None:
    now = database_now(db)
    row = (
        db.query(ArchiveIntegrityDirectoryWork)
        .filter(
            ArchiveIntegrityDirectoryWork.scan_id == scan.id,
            ArchiveIntegrityDirectoryWork.status.in_(("queued", "interrupted")),
        )
        .order_by(ArchiveIntegrityDirectoryWork.root_id.asc(), ArchiveIntegrityDirectoryWork.relative_directory.asc())
        .with_for_update(skip_locked=True)
        .first()
    )
    if row is None:
        db.commit()
        return None
    row.status = "claimed"
    row.owner_instance_id = owner_instance_id[:128]
    row.attempt_count = int(row.attempt_count or 0) + 1
    row.heartbeat_at = now
    row.lease_expires_at = now + timedelta(seconds=SCAN_WORKER_LEASE_SECONDS)
    row.reason_code = None
    row.updated_at = now
    db.add(row)
    db.commit()
    return row


def _process_directory_unit(
    db: Session,
    scan: ArchiveIntegrityScan,
    work: ArchiveIntegrityDirectoryWork,
    heartbeat: OperationHeartbeatController,
    worker_lease: WorkerLeaseHandle,
) -> None:
    root_entry = _root_by_snapshot(db, scan).get(str(work.root_id))
    if root_entry is None:
        work.status = "failed"
        work.reason_code = "archive_root_snapshot_missing"
        work.completed_at = _utcnow()
        scan.failed_count += 1
        db.add_all((work, scan))
        db.commit()
        return
    root, snapshot, access = root_entry
    if (
        str(snapshot.get("snapshot_key")) != _root_snapshot_key(root)
        or access.get("read_access_state") != "available"
        or snapshot.get("access_identity") != _root_access_identity(root, access)
    ):
        work.status = "failed"
        work.reason_code = "archive_root_changed_or_unavailable"
        work.completed_at = _utcnow()
        scan.failed_count += 1
        scan.is_stale = True
        db.add_all((work, scan))
        db.commit()
        return

    relative_directory = _normalize_relative(work.relative_directory)
    if relative_directory is None:
        work.status = "failed"
        work.reason_code = "integrity_directory_identity_invalid"
        work.completed_at = _utcnow()
        scan.failed_count += 1
        db.add_all((work, scan))
        db.commit()
        return
    try:
        directory_path = safe_resolve_relative_for_root(relative_directory, root)
        directory_stat = directory_path.lstat()
        if stat_module.S_ISLNK(directory_stat.st_mode) or not stat_module.S_ISDIR(directory_stat.st_mode):
            raise OSError("integrity_directory_not_safe")
        entries_seen = 0
        child_count = 0
        file_count = 0
        checked_bytes = 0
        commit_slice = max(1, int(DIRECTORY_COMMIT_SLICE))
        directory_identity = (
            int(directory_stat.st_dev),
            int(directory_stat.st_ino),
            int(directory_stat.st_mtime_ns),
        )

        def checkpoint() -> None:
            now = database_now(db)
            work.heartbeat_at = now
            work.lease_expires_at = now + timedelta(seconds=SCAN_WORKER_LEASE_SECONDS)
            work.updated_at = now
            db.add(work)
            db.commit()
            heartbeat.touch(force=True)
            with Session(bind=db.get_bind()) as lease_db:
                renew_worker_lease(lease_db, worker_lease, lease_seconds=SCAN_WORKER_LEASE_SECONDS)

        with os.scandir(directory_path) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen % 50 == 0:
                    heartbeat.touch(force=True)
                child_relative = _normalize_relative(f"{relative_directory}/{entry.name}")
                if child_relative is None:
                    if entries_seen % commit_slice == 0:
                        checkpoint()
                    continue
                entry_stat = entry.stat(follow_symlinks=False)
                if stat_module.S_ISDIR(entry_stat.st_mode) and not stat_module.S_ISLNK(entry_stat.st_mode):
                    existing = (
                        db.query(ArchiveIntegrityDirectoryWork.id)
                        .filter(
                            ArchiveIntegrityDirectoryWork.scan_id == scan.id,
                            ArchiveIntegrityDirectoryWork.root_id == str(root.id),
                            ArchiveIntegrityDirectoryWork.relative_directory == child_relative,
                        )
                        .first()
                    )
                    if existing is None:
                        db.add(
                            ArchiveIntegrityDirectoryWork(
                                id=str(uuid.uuid4()),
                                scan_id=scan.id,
                                root_id=str(root.id),
                                root_snapshot_key=str(snapshot["snapshot_key"]),
                                physical_identity=str(root.physical_identity or "") or None,
                                relative_directory=child_relative,
                                status="queued",
                            )
                        )
                    child_count += 1
                else:
                    _classify_filesystem_entry(
                        db,
                        scan=scan,
                        root=root,
                        snapshot=snapshot,
                        path=Path(entry.path),
                        relative_ref=child_relative,
                        entry_stat=entry_stat,
                    )
                    file_count += 1
                    checked_bytes += int(entry_stat.st_size or 0)
                if entries_seen % commit_slice == 0:
                    checkpoint()
        final_directory_stat = directory_path.lstat()
        if (
            stat_module.S_ISLNK(final_directory_stat.st_mode)
            or not stat_module.S_ISDIR(final_directory_stat.st_mode)
            or directory_identity
            != (
                int(final_directory_stat.st_dev),
                int(final_directory_stat.st_ino),
                int(final_directory_stat.st_mtime_ns),
            )
        ):
            raise RuntimeError("integrity_directory_changed_during_scan")
        work.status = "completed"
        work.discovered_directory_count = child_count
        work.discovered_file_count = file_count
        work.reason_code = None
        scan.checked_count += file_count
        scan.checked_bytes += checked_bytes
    except StorageOperationLeaseLost:
        db.rollback()
        raise
    except RuntimeError as exc:
        work.status = "failed"
        work.reason_code = str(exc)[:96]
        scan.failed_count += 1
    except (FileNotFoundError, PermissionError, OSError):
        work.status = "failed"
        work.reason_code = "integrity_directory_unavailable"
        scan.failed_count += 1
    work.owner_instance_id = None
    work.lease_expires_at = None
    work.heartbeat_at = _utcnow()
    work.completed_at = _utcnow()
    work.updated_at = _utcnow()
    scan.heartbeat_at = _utcnow()
    scan.updated_at = _utcnow()
    db.add_all((work, scan))
    db.commit()
    heartbeat_operation(
        db,
        heartbeat.handle,
        progress=_operation_progress(scan),
        lease_seconds=SCAN_OPERATION_LEASE_SECONDS,
    )


def _phase_progress_counts(scan: ArchiveIntegrityScan) -> tuple[int, int, int]:
    planned = max(0, int(scan.planned_count or 0))
    checked = max(0, int(scan.checked_count or 0))
    metadata_planned = max(0, planned - int(scan.skipped_count or 0))
    return planned, min(checked, metadata_planned), max(checked - metadata_planned, 0)


def _operation_progress(scan: ArchiveIntegrityScan) -> dict[str, Any]:
    planned, metadata_checked, filesystem_checked = _phase_progress_counts(scan)
    return {
        "scan_id": scan.id,
        "phase": scan.phase,
        "planned_count": planned,
        "checked_count": int(scan.checked_count or 0),
        "metadata_checked_count": metadata_checked,
        "filesystem_checked_count": filesystem_checked,
        "skipped_count": int(scan.skipped_count or 0),
        "found_count": int(scan.found_count or 0),
        "failed_count": int(scan.failed_count or 0),
        "checked_bytes": int(scan.checked_bytes or 0),
    }


def _refresh_scan_summary(db: Session, scan: ArchiveIntegrityScan) -> None:
    rows = (
        db.query(ArchiveIntegrityFinding.category, func.count(ArchiveIntegrityFinding.id))
        .filter(ArchiveIntegrityFinding.scan_id == scan.id, ArchiveIntegrityFinding.is_active.is_(True))
        .group_by(ArchiveIntegrityFinding.category)
        .order_by(ArchiveIntegrityFinding.category.asc())
        .all()
    )
    counts = {str(category): int(count) for category, count in rows[:64]}
    scan.category_summary = counts
    scan.found_count = int(sum(counts.values()))
    impact_rows = (
        db.query(ArchiveIntegrityFinding.impact_key, func.count(ArchiveIntegrityFinding.id))
        .filter(ArchiveIntegrityFinding.scan_id == scan.id, ArchiveIntegrityFinding.is_active.is_(True))
        .group_by(ArchiveIntegrityFinding.impact_key)
        .order_by(ArchiveIntegrityFinding.impact_key.asc())
        .all()
    )
    scan.impact_summary = {str(key): int(count) for key, count in impact_rows[:32]}
    root_rows = (
        db.query(ArchiveIntegrityFinding.root_label_snapshot, func.count(ArchiveIntegrityFinding.id))
        .filter(ArchiveIntegrityFinding.scan_id == scan.id, ArchiveIntegrityFinding.is_active.is_(True))
        .group_by(ArchiveIntegrityFinding.root_label_snapshot)
        .order_by(ArchiveIntegrityFinding.root_label_snapshot.asc())
        .limit(32)
        .all()
    )
    scan.root_summary = {str(label or "Archive"): int(count) for label, count in root_rows}


def _root_snapshot_stale(db: Session, scan: ArchiveIntegrityScan) -> bool:
    _roots, current = _scan_roots(db)
    current_by_id = {str(item["root_id"]): item for item in current}
    expected = list(scan.root_snapshot or [])
    if set(current_by_id) != {str(item.get("root_id")) for item in expected}:
        return True
    return any(
        current_by_id[str(item.get("root_id"))].get("snapshot_key") != item.get("snapshot_key")
        or current_by_id[str(item.get("root_id"))].get("access_identity") != item.get("access_identity")
        for item in expected
    )


def _terminalize_scan(
    db: Session,
    scan: ArchiveIntegrityScan,
    handle,
    *,
    status: str | None = None,
    reason_code: str | None = None,
) -> None:
    _refresh_scan_summary(db, scan)
    scan.is_stale = bool(scan.is_stale or _root_snapshot_stale(db, scan))
    terminal = status or ("partial" if scan.failed_count or scan.is_stale else "completed")
    now = database_now(db)
    scan.status = terminal
    scan.phase = "completed" if terminal in {"completed", "partial"} else terminal
    scan.reason_code = reason_code or (
        "archive_integrity_scan_stale" if scan.is_stale else "archive_integrity_scan_partial" if terminal == "partial" else None
    )
    scan.retry_mode = "new_scan" if terminal in {"partial", "failed"} else None
    scan.next_action = "retry_integrity_scan" if terminal in {"partial", "failed"} else None
    scan.finished_at = now
    scan.heartbeat_at = now
    scan.updated_at = now
    scan.active_slot = None
    db.add(scan)
    result = _scan_terminal_result(scan, terminal)
    progress = _operation_progress(scan)
    stage_operation_terminal(
        db,
        handle,
        status=terminal,
        result=result,
        progress=progress,
        reason_code=scan.reason_code,
        next_action=scan.next_action,
        retry_mode=scan.retry_mode,
        retry_allowed=terminal in {"partial", "failed"},
    )
    db.commit()
    operation = db.get(StorageOperation, scan.operation_id)
    ensure_operation_terminal_audit(db, operation)
    _ensure_scan_terminal_audit(db, scan)


def _scan_terminal_result(scan: ArchiveIntegrityScan, status: str | None = None) -> dict[str, Any]:
    terminal = str(status or scan.status)
    return {
        "status": terminal,
        "scan_id": scan.id,
        "found_count": int(scan.found_count or 0),
        "failed_count": int(scan.failed_count or 0),
        "stale": bool(scan.is_stale),
        "category_count": len(scan.category_summary or {}),
    }


def _scan_outer_terminal_matches(scan: ArchiveIntegrityScan, operation: StorageOperation) -> bool:
    if str(operation.status) != str(scan.status):
        return False
    actual = dict(operation.result or {})
    return all(actual.get(key) == value for key, value in _scan_terminal_result(scan).items())


def _ensure_scan_terminal_audit(db: Session, scan: ArchiveIntegrityScan) -> None:
    if scan.status not in TERMINAL_SCAN_STATUSES:
        return
    event_type = f"archive_integrity.scan_{scan.status}"
    exists = (
        db.query(AuditEvent.id)
        .filter(
            AuditEvent.event_type == event_type,
            AuditEvent.target_type == "archive_integrity_scan",
            AuditEvent.target_id == str(scan.id),
        )
        .first()
    )
    if exists is not None:
        return
    create_event(
        db=db,
        actor=None,
        category="storage",
        event_type=event_type,
        severity="info" if scan.status == "completed" else "warning",
        message_ru="Archive integrity scan finished",
        message_en="Archive integrity scan finished",
        target_type="archive_integrity_scan",
        target_id=scan.id,
        metadata={
            "status": scan.status,
            "finding_count": int(scan.found_count or 0),
            "failed_count": int(scan.failed_count or 0),
            "stale": bool(scan.is_stale),
            "category_counts": dict(scan.category_summary or {}),
        },
    )


def _recover_terminal_scan(db: Session, scan: ArchiveIntegrityScan, operation: StorageOperation) -> bool:
    if scan.status not in TERMINAL_SCAN_STATUSES or not scan.active_slot:
        return False
    if operation.status in {"completed", "partial", "failed", "cancelled"}:
        if _scan_outer_terminal_matches(scan, operation):
            scan.active_slot = None
            scan.updated_at = database_now(db)
            db.add(scan)
            db.commit()
            ensure_operation_terminal_audit(db, operation)
            _ensure_scan_terminal_audit(db, scan)
        return True
    try:
        claimed = reclaim_operation_with_conflicts(
            db,
            operation_id=str(operation.id),
            operation_type=SCAN_OPERATION_TYPE,
            request_identity=_scan_identity(scan.id),
            idempotency_key=str(operation.idempotency_key),
            owner_instance_id=operation_instance_id("integrity-scan-terminal-recovery"),
        )
    except (StorageOperationConflict, StorageOperationLeaseLost):
        db.rollback()
        return True
    if claimed.get("state") == "claimed":
        stage_operation_terminal(
            db,
            claimed["handle"],
            status=scan.status,
            result=_scan_terminal_result(scan),
            progress=_operation_progress(scan),
            reason_code=scan.reason_code,
            next_action=scan.next_action,
            retry_mode=scan.retry_mode,
            retry_allowed=scan.status in {"partial", "failed"},
        )
        scan.active_slot = None
        scan.updated_at = database_now(db)
        db.add(scan)
        db.commit()
        operation = db.get(StorageOperation, scan.operation_id)
        ensure_operation_terminal_audit(db, operation)
        _ensure_scan_terminal_audit(db, scan)
    return True


def _unlogged_terminal_scan_id(db: Session) -> str | None:
    scan = ArchiveIntegrityScan
    operation = StorageOperation
    operation_audit = db.query(AuditEvent.id).filter(
        AuditEvent.event_type == "storage_operation.finished", AuditEvent.target_type == "storage_operation",
        AuditEvent.target_id == operation.id,
    ).exists()
    scan_audit = db.query(AuditEvent.id).filter(
        AuditEvent.event_type == literal("archive_integrity.scan_") + scan.status,
        AuditEvent.target_type == "archive_integrity_scan", AuditEvent.target_id == scan.id,
    ).exists()
    rows = (
        db.query(scan, operation).join(operation, operation.id == scan.operation_id)
        .filter(scan.status.in_(tuple(TERMINAL_SCAN_STATUSES)), scan.active_slot.is_(None),
                operation.status == scan.status, or_(~operation_audit, ~scan_audit))
        .order_by(scan.finished_at.desc(), scan.id.desc())
        .limit(16)
        .all()
    )
    return next((str(scan.id) for scan, operation in rows if _scan_outer_terminal_matches(scan, operation)), None)


def _recover_terminal_scan_audit_once(db: Session, scan_id=None) -> bool:
    if scan_id is None:
        scan_id = _unlogged_terminal_scan_id(db)
    scans = [db.get(ArchiveIntegrityScan, scan_id)] if scan_id is not None else []
    for scan in scans:
        if scan is None or scan.active_slot is not None or scan.status not in TERMINAL_SCAN_STATUSES:
            continue
        operation = db.get(StorageOperation, str(scan.operation_id))
        if operation is None or not _scan_outer_terminal_matches(scan, operation):
            continue
        operation_audit = (
            db.query(AuditEvent.id)
            .filter(
                AuditEvent.event_type == "storage_operation.finished",
                AuditEvent.target_type == "storage_operation",
                AuditEvent.target_id == str(operation.id),
            )
            .first()
        )
        scan_audit = (
            db.query(AuditEvent.id)
            .filter(
                AuditEvent.event_type == f"archive_integrity.scan_{scan.status}",
                AuditEvent.target_type == "archive_integrity_scan",
                AuditEvent.target_id == str(scan.id),
            )
            .first()
        )
        if operation_audit is None:
            ensure_operation_terminal_audit(db, operation)
        if scan_audit is None:
            _ensure_scan_terminal_audit(db, scan)
        if operation_audit is None or scan_audit is None:
            return True
    return False


def _reset_interrupted_directory_work(db: Session, scan: ArchiveIntegrityScan) -> None:
    now = database_now(db)
    rows = (
        db.query(ArchiveIntegrityDirectoryWork)
        .filter(
            ArchiveIntegrityDirectoryWork.scan_id == scan.id,
            ArchiveIntegrityDirectoryWork.status == "claimed",
            ArchiveIntegrityDirectoryWork.lease_expires_at.isnot(None),
            ArchiveIntegrityDirectoryWork.lease_expires_at <= now,
        )
        .limit(128)
        .all()
    )
    for row in rows:
        row.status = "interrupted"
        row.owner_instance_id = None
        row.lease_expires_at = None
        row.reason_code = "integrity_directory_worker_interrupted"
        row.updated_at = now
        db.add(row)
    if rows:
        db.commit()


def _run_scan(db: Session, scan: ArchiveIntegrityScan, worker_lease: WorkerLeaseHandle) -> None:
    operation = db.get(StorageOperation, scan.operation_id)
    if operation is None:
        scan.status = "failed"
        scan.reason_code = "integrity_scan_operation_missing"
        scan.active_slot = None
        scan.finished_at = database_now(db)
        db.add(scan)
        db.commit()
        return
    if _recover_terminal_scan(db, scan, operation):
        return
    if operation.status == "cancelled":
        scan.status = "cancelled"
        scan.phase = "cancelled"
        scan.finished_at = database_now(db)
        scan.active_slot = None
        db.add(scan)
        db.commit()
        return

    claimed = reclaim_operation_with_conflicts(
        db,
        operation_id=str(operation.id),
        operation_type=SCAN_OPERATION_TYPE,
        request_identity=_scan_identity(scan.id),
        idempotency_key=str(operation.idempotency_key),
        owner_instance_id=operation_instance_id("integrity-scan-worker"),
    )
    if claimed.get("state") == "terminal":
        scan.active_slot = None
        db.add(scan)
        db.commit()
        return
    if claimed.get("state") != "claimed":
        return
    handle = claimed["handle"]
    heartbeat = OperationHeartbeatController(db.get_bind(), handle, interval_seconds=30)
    scan.status = "running"
    scan.started_at = scan.started_at or database_now(db)
    scan.heartbeat_at = database_now(db)
    db.add(scan)
    db.commit()
    _reset_interrupted_directory_work(db, scan)

    try:
        while not _worker_stop.is_set():
            scan = db.get(ArchiveIntegrityScan, scan.id)
            if scan is None:
                raise RuntimeError("integrity_scan_disappeared")
            operation = db.get(StorageOperation, scan.operation_id)
            if scan.cancel_requested or (operation and operation.status == "cancel_requested"):
                _terminalize_scan(db, scan, handle, status="cancelled", reason_code="archive_integrity_scan_cancelled")
                return
            with Session(bind=db.get_bind()) as lease_db:
                renew_worker_lease(lease_db, worker_lease, lease_seconds=SCAN_WORKER_LEASE_SECONDS)
            if scan.phase == "metadata":
                _process_metadata_unit(db, scan, heartbeat)
                continue
            work = _claim_directory(db, scan, str(worker_lease.owner_instance_id))
            if work is not None:
                _process_directory_unit(db, scan, work, heartbeat, worker_lease)
                continue
            incomplete = (
                db.query(ArchiveIntegrityDirectoryWork.id)
                .filter(
                    ArchiveIntegrityDirectoryWork.scan_id == scan.id,
                    ArchiveIntegrityDirectoryWork.status.in_(("queued", "claimed", "interrupted")),
                )
                .first()
            )
            if incomplete is not None:
                time.sleep(0.1)
                continue
            _terminalize_scan(db, scan, handle)
            return
    except (StorageOperationLeaseLost, StorageOperationConflict):
        db.rollback()
        scan = db.get(ArchiveIntegrityScan, scan.id)
        if scan and scan.status not in TERMINAL_SCAN_STATUSES:
            scan.status = "interrupted"
            scan.reason_code = "archive_integrity_scan_authority_lost"
            scan.retry_mode = "resume"
            db.add(scan)
            db.commit()
    except Exception:
        db.rollback()
        scan = db.get(ArchiveIntegrityScan, scan.id)
        if scan and scan.status not in TERMINAL_SCAN_STATUSES:
            try:
                _terminalize_scan(
                    db,
                    scan,
                    handle,
                    status="failed",
                    reason_code="archive_integrity_scan_failed",
                )
            except Exception:
                db.rollback()
                scan = db.get(ArchiveIntegrityScan, scan.id)
                if scan:
                    scan.status = "interrupted"
                    scan.reason_code = "archive_integrity_scan_terminal_persistence_failed"
                    db.add(scan)
                    db.commit()


_INTEGRITY_RECOVERY_POLL_SECONDS = 30


def run_integrity_worker_once(*, maintenance=True) -> bool:
    from app.services.archive_integrity_remediation import (
        bound_remediation_recovery_exists,
        recover_pending_remediation_once,
        recover_terminal_remediation_audit_once,
        unbound_remediation_recovery_id,
        unlogged_terminal_remediation_id,
    )
    from app.services.archive_integrity_review import BATCH_TYPE, run_review_batch_once
    from app.services.storage_operations_foundation import ACTIVE_OPERATION_STATUSES

    owner_instance_id = operation_instance_id("integrity-worker")
    with SessionLocal() as db:
        remediation_due, review_due, scan_due = db.query(
            bound_remediation_recovery_exists(db),
            db.query(StorageOperation.id).filter(
                StorageOperation.operation_type == BATCH_TYPE,
                StorageOperation.status.in_(tuple(ACTIVE_OPERATION_STATUSES)),
            ).exists(),
            db.query(ArchiveIntegrityScan.id).filter(ArchiveIntegrityScan.active_slot == SCAN_ACTIVE_SLOT).exists(),
        ).one()
        unbound_id = audit_plan_id = audit_scan_id = None
        if maintenance:
            if not remediation_due:
                unbound_id = unbound_remediation_recovery_id(db)
            if not remediation_due and unbound_id is None:
                audit_plan_id = unlogged_terminal_remediation_id(db)
                if audit_plan_id is None:
                    audit_scan_id = _unlogged_terminal_scan_id(db)
        if not (remediation_due or review_due or scan_due or unbound_id or audit_plan_id or audit_scan_id):
            return False
        worker_lease = acquire_worker_lease(
            db,
            worker_key=SCAN_WORKER_KEY,
            owner_instance_id=owner_instance_id,
            lease_seconds=SCAN_WORKER_LEASE_SECONDS,
        )
        if worker_lease is None:
            return False
        try:
            if (remediation_due or unbound_id) and recover_pending_remediation_once(
                db, unbound_plan_id=unbound_id, scan_unbound=False,
            ):
                return True
            if audit_plan_id and recover_terminal_remediation_audit_once(db, plan_id=audit_plan_id):
                return True
            if audit_scan_id and _recover_terminal_scan_audit_once(db, audit_scan_id):
                return True
            if review_due and run_review_batch_once(db, worker_lease):
                return True
            scan = _active_scan(db) if scan_due else None
            if scan is None:
                return False
            _run_scan(db, scan, worker_lease)
            return True
        finally:
            try:
                release_worker_lease(db, worker_lease)
            except Exception:
                db.rollback()


def _worker_loop() -> None:
    next_maintenance = 0.0
    while True:
        stopping, signaled = wait_for_work(integrity_wake, _worker_stop, SCAN_POLL_SECONDS)
        if stopping:
            return
        try:
            now = time.monotonic()
            maintenance = signaled or now >= next_maintenance
            did_work = run_integrity_worker_once(maintenance=maintenance)
            if maintenance:
                next_maintenance = now + (SCAN_POLL_SECONDS if did_work else _INTEGRITY_RECOVERY_POLL_SECONDS)
        except Exception:
            time.sleep(SCAN_POLL_SECONDS)


def start_archive_integrity_worker() -> None:
    global _worker_thread
    with _worker_lock:
        if _worker_thread is not None and _worker_thread.is_alive():
            return
        _worker_stop.clear()
        _worker_thread = threading.Thread(target=_worker_loop, name="archive-integrity-worker", daemon=True)
        _worker_thread.start()


def stop_archive_integrity_worker() -> None:
    global _worker_thread
    with _worker_lock:
        _worker_stop.set()
        integrity_wake.set()
        thread = _worker_thread
        _worker_thread = None
    if thread is not None:
        thread.join(timeout=5)


def _public_operation(db: Session, scan: ArchiveIntegrityScan) -> dict[str, Any] | None:
    operation = db.get(StorageOperation, scan.operation_id)
    return public_operation_summary(operation, now=database_now(db)) if operation else None


def public_scan(
    db: Session,
    scan: ArchiveIntegrityScan,
    *,
    replayed: bool = False,
    coalesced: bool = False,
) -> dict[str, Any]:
    planned, metadata_checked, filesystem_checked = _phase_progress_counts(scan)
    stale = bool(scan.is_stale)
    return {
        "scan_id": scan.id,
        "operation_id": scan.operation_id,
        "status": scan.status,
        "phase": scan.phase,
        "stale": stale,
        "progress": {
            "planned_count": planned,
            "checked_count": int(scan.checked_count or 0),
            "metadata_checked_count": metadata_checked,
            "filesystem_checked_count": filesystem_checked,
            "skipped_count": int(scan.skipped_count or 0),
            "found_count": 0 if stale else int(scan.found_count or 0),
            "failed_count": int(scan.failed_count or 0),
            "checked_bytes": int(scan.checked_bytes or 0),
        },
        "category_counts": {} if stale else dict(scan.category_summary or {}),
        "impact_counts": {} if stale else dict(scan.impact_summary or {}),
        "root_counts": {} if stale else dict(scan.root_summary or {}),
        "reason_code": scan.reason_code,
        "next_action": scan.next_action,
        "retry_mode": scan.retry_mode,
        "created_at": scan.created_at.isoformat() if scan.created_at else None,
        "started_at": scan.started_at.isoformat() if scan.started_at else None,
        "finished_at": scan.finished_at.isoformat() if scan.finished_at else None,
        "operation": _public_operation(db, scan),
        "replayed": bool(replayed),
        "coalesced": bool(coalesced),
    }


def latest_integrity_scan(db: Session) -> dict[str, Any]:
    scan = (
        db.query(ArchiveIntegrityScan)
        .order_by(ArchiveIntegrityScan.created_at.desc(), ArchiveIntegrityScan.id.desc())
        .first()
    )
    if scan is None:
        return {
            "status": "not_run",
            "scan_id": None,
            "operation_id": None,
            "stale": False,
            "progress": {
                "planned_count": 0,
                "checked_count": 0,
                "metadata_checked_count": 0,
                "filesystem_checked_count": 0,
                "found_count": 0,
                "failed_count": 0,
                "checked_bytes": 0,
            },
            "category_counts": {},
            "impact_counts": {},
            "root_counts": {},
            "operation": None,
        }
    return public_scan(db, scan)


def get_integrity_scan(db: Session, scan_id: str) -> dict[str, Any] | None:
    scan = db.get(ArchiveIntegrityScan, str(scan_id))
    return public_scan(db, scan) if scan else None


def cancel_integrity_scan(db: Session, scan_id: str, *, actor: Any) -> dict[str, Any]:
    scan = db.get(ArchiveIntegrityScan, str(scan_id))
    if scan is None:
        raise StorageOperationContractError("archive_integrity_scan_not_found")
    if scan.actor_user_id != getattr(actor, "id", None):
        raise StorageOperationContractError("archive_integrity_scan_actor_mismatch")
    operation = request_operation_cancel(db, scan.operation_id, actor=actor)
    if operation.get("status") == "cancelled":
        scan.status = "cancelled"
        scan.phase = "cancelled"
        scan.finished_at = database_now(db)
        scan.active_slot = None
    else:
        scan.status = "cancel_requested"
        scan.cancel_requested = True
    scan.updated_at = database_now(db)
    db.add(scan)
    db.commit()
    return public_scan(db, scan)


def _public_finding(finding: ArchiveIntegrityFinding, *, role: str | None) -> dict[str, Any]:
    action_allowed = bool(
        finding.action_key
        and finding.required_permission
        and user_has_permission(str(role or ""), str(finding.required_permission))
    )
    return {
        "finding_id": finding.id,
        "category": finding.category,
        "severity": finding.severity,
        "impact_key": finding.impact_key,
        "root_label": finding.root_label_snapshot,
        "camera_name": finding.camera_name_snapshot,
        "display_name": finding.display_name,
        "action_key": finding.action_key if action_allowed else None,
        "action_allowed": action_allowed,
        "required_permission": finding.required_permission,
        "confirmation_level": finding.confirmation_level if action_allowed else None,
        "no_action_reason": finding.no_action_reason if not action_allowed else None,
        "next_action": finding.next_action,
        "retry_mode": finding.retry_mode,
        "observation_count": int(finding.observation_count or 1),
        "state": finding.state,
        "stale": finding.state == "stale" or not bool(finding.is_active),
    }


def list_integrity_findings(
    db: Session,
    scan_id: str,
    *,
    role: str | None,
    cursor: str | None = None,
    limit: int = FINDING_PAGE_DEFAULT,
    category: str | None = None,
    impact: str | None = None,
    state: str = "active",
    camera_id: int | None = None,
    root_id: str | None = None,
    search: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
) -> dict[str, Any]:
    from app.services.archive_integrity_review import list_review_findings
    return list_review_findings(db, str(scan_id), role=role, cursor=cursor, limit=limit,
        filters={"category": category, "impact": impact, "state": state, "camera_id": camera_id,
                 "root_id": root_id, "search": search, "date_from": date_from, "date_to": date_to})


def latest_integrity_summary_for_status(db: Session) -> dict[str, Any]:
    scan = (
        db.query(ArchiveIntegrityScan)
        .order_by(ArchiveIntegrityScan.created_at.desc(), ArchiveIntegrityScan.id.desc())
        .first()
    )
    if scan is None:
        return {
            "evidence_status": "not_checked",
            "status": "not_run",
            "problem_count": 0,
            "problem_file_count": 0,
            "category_counts": {},
            "last_checked_at": None,
            "active": False,
            "scan_id": None,
        }
    stale = bool(scan.is_stale)
    active = scan.status in ACTIVE_SCAN_STATUSES and not stale
    return {
        "evidence_status": "stale" if stale else "running" if active else scan.status,
        "status": scan.status,
        "problem_count": 0 if stale else int(scan.found_count or 0),
        "problem_file_count": 0 if stale else int(scan.found_count or 0),
        "category_counts": {} if stale else dict(scan.category_summary or {}),
        "last_checked_at": scan.finished_at.isoformat() if scan.finished_at else scan.heartbeat_at.isoformat() if scan.heartbeat_at else None,
        "active": active,
        "scan_id": scan.id,
        "phase": scan.phase,
        "checked_count": int(scan.checked_count or 0),
        "failed_count": int(scan.failed_count or 0),
    }


def acquire_remediation_plan_coordinator(db: Session) -> CoordinatorLeaseSession:
    deadline = time.monotonic() + REMEDIATION_PLAN_COORDINATOR_WAIT_SECONDS
    owner = operation_instance_id("integrity-plan-transition")
    while True:
        with Session(bind=db.get_bind()) as lease_db:
            handle = acquire_worker_lease(
                lease_db,
                worker_key=REMEDIATION_PLAN_COORDINATOR_KEY,
                owner_instance_id=owner,
                lease_seconds=REMEDIATION_PLAN_COORDINATOR_LEASE_SECONDS,
            )
        if handle is not None:
            coordinator = CoordinatorLeaseSession(
                db.get_bind(),
                handle,
                lease_seconds=REMEDIATION_PLAN_COORDINATOR_LEASE_SECONDS,
            )
            try:
                coordinator.start()
            except Exception:
                coordinator.close()
                raise
            return coordinator
        if time.monotonic() >= deadline:
            raise StorageOperationConflict(
                {
                    "reason_code": "archive_integrity_plan_transition_busy",
                    "retryable": True,
                }
            )
        time.sleep(0.025)


def remediation_apply_operation_identity(
    plan: ArchiveIntegrityRemediationPlan,
) -> tuple[dict[str, str], str]:
    return (
        {
            "plan_id": str(plan.id),
            "canonical_hash": str(plan.canonical_hash),
            "action": str(plan.action_kind),
        },
        hashlib.sha256(str(plan.id).encode("ascii")).hexdigest(),
    )


def remediation_apply_operation_candidates(
    db: Session,
    plan: ArchiveIntegrityRemediationPlan,
) -> list[StorageOperation]:
    operation_type = REMEDIATION_ACTION_OPERATION_TYPES.get(str(plan.action_kind))
    if operation_type is None:
        return []
    identity, idempotency_key = remediation_apply_operation_identity(plan)
    fingerprint = request_fingerprint(identity)
    return (
        db.query(StorageOperation)
        .filter(
            StorageOperation.operation_type == operation_type,
            or_(
                StorageOperation.domain_ref == str(plan.id),
                and_(
                    StorageOperation.actor_key == str(plan.actor_key),
                    StorageOperation.idempotency_key == idempotency_key,
                    StorageOperation.request_fingerprint == fingerprint,
                ),
            )
        )
        .order_by(StorageOperation.created_at.asc(), StorageOperation.id.asc())
        .limit(2)
        .all()
    )


def _json_value_absent(column):
    return or_(column.is_(None), cast(column, String) == "null")


def _json_value_present(column):
    return and_(column.isnot(None), cast(column, String) != "null")


def _operation_terminal_evidence(operation_id, *, expected_status=None):
    operation = aliased(StorageOperation)
    status_condition = (
        operation.status == expected_status
        if expected_status is not None
        else operation.status.in_(tuple(TERMINAL_OPERATION_STATUSES))
    )
    return and_(
        operation_id.isnot(None),
        exists(
            select(operation.id).where(
                operation.id == operation_id,
                status_condition,
                operation.finished_at.isnot(None),
                _json_value_present(operation.result),
            )
        ),
        exists(
            select(AuditEvent.id).where(
                AuditEvent.event_type == "storage_operation.finished",
                AuditEvent.target_type == "storage_operation",
                AuditEvent.target_id == operation_id,
            )
        ),
    )


def _remediation_apply_operation_type_match(operation):
    return or_(
        *(
            and_(
                ArchiveIntegrityRemediationPlan.action_kind == action_kind,
                operation.operation_type == operation_type,
            )
            for action_kind, operation_type in REMEDIATION_ACTION_OPERATION_TYPES.items()
        )
    )


def _unbound_remediation_apply_operation_exists(dialect_name: str):
    operation = aliased(StorageOperation)
    identities = [
        and_(
            operation.domain_ref == ArchiveIntegrityRemediationPlan.id,
            _remediation_apply_operation_type_match(operation),
        )
    ]
    if dialect_name == "postgresql":
        expected_idempotency = func.encode(
            func.sha256(func.convert_to(ArchiveIntegrityRemediationPlan.id, literal("UTF8"))),
            literal("hex"),
        )
        fingerprint_payload = func.concat(
            literal('{"action":"'),
            ArchiveIntegrityRemediationPlan.action_kind,
            literal('","canonical_hash":"'),
            ArchiveIntegrityRemediationPlan.canonical_hash,
            literal('","plan_id":"'),
            ArchiveIntegrityRemediationPlan.id,
            literal('"}'),
        )
        expected_fingerprint = func.encode(
            func.sha256(func.convert_to(fingerprint_payload, literal("UTF8"))),
            literal("hex"),
        )
        identities.append(
            and_(
                operation.actor_key == ArchiveIntegrityRemediationPlan.actor_key,
                _remediation_apply_operation_type_match(operation),
                operation.idempotency_key == expected_idempotency,
                operation.request_fingerprint == expected_fingerprint,
            )
        )
    return exists(
        select(operation.id)
        .where(or_(*identities))
        .correlate(ArchiveIntegrityRemediationPlan)
    )


def _never_applied_plan_retirement_evidence(current: datetime, *, dialect_name: str):
    item_count = (
        select(func.count(ArchiveIntegrityRemediationItem.id))
        .where(ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id)
        .correlate(ArchiveIntegrityRemediationPlan)
        .scalar_subquery()
    )
    unsafe_item = exists(
        select(ArchiveIntegrityRemediationItem.id)
        .where(
            ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id,
            or_(
                ArchiveIntegrityRemediationItem.state != "prepared",
                ArchiveIntegrityRemediationItem.result_code.isnot(None),
                ArchiveIntegrityRemediationItem.quarantine_ref.isnot(None),
            ),
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    mismatched_item = exists(
        select(ArchiveIntegrityRemediationItem.id)
        .where(
            ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id,
            or_(
                ArchiveIntegrityRemediationItem.finding_id
                != ArchiveIntegrityRemediationPlan.finding_id,
                ArchiveIntegrityRemediationItem.item_index < 0,
                ArchiveIntegrityRemediationItem.item_index
                >= ArchiveIntegrityRemediationPlan.item_count,
                or_(
                    *(
                        and_(
                            ArchiveIntegrityRemediationPlan.action_kind == action_kind,
                            ArchiveIntegrityRemediationItem.intended_mutation != mutation,
                        )
                        for action_kind, mutation in REMEDIATION_ACTION_MUTATIONS.items()
                    )
                ),
            ),
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    distinct_item_indexes = (
        select(func.count(func.distinct(ArchiveIntegrityRemediationItem.item_index)))
        .where(ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id)
        .correlate(ArchiveIntegrityRemediationPlan)
        .scalar_subquery()
    )
    minimum_item_index = (
        select(func.min(ArchiveIntegrityRemediationItem.item_index))
        .where(ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id)
        .correlate(ArchiveIntegrityRemediationPlan)
        .scalar_subquery()
    )
    maximum_item_index = (
        select(func.max(ArchiveIntegrityRemediationItem.item_index))
        .where(ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id)
        .correlate(ArchiveIntegrityRemediationPlan)
        .scalar_subquery()
    )
    matching_finding = exists(
        select(ArchiveIntegrityFinding.id)
        .where(
            ArchiveIntegrityFinding.id == ArchiveIntegrityRemediationPlan.finding_id,
            ArchiveIntegrityFinding.scan_id == ArchiveIntegrityRemediationPlan.scan_id,
            ArchiveIntegrityFinding.action_key == ArchiveIntegrityRemediationPlan.action_kind,
            ArchiveIntegrityFinding.required_permission
            == ArchiveIntegrityRemediationPlan.required_permission,
            ArchiveIntegrityFinding.confirmation_level
            == ArchiveIntegrityRemediationPlan.confirmation_level,
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    prepare_operation = aliased(StorageOperation)
    exact_prepare_operation = exists(
        select(prepare_operation.id)
        .where(
            prepare_operation.id == ArchiveIntegrityRemediationPlan.operation_id,
            prepare_operation.operation_type == "integrity_plan_prepare",
            prepare_operation.status == "completed",
            prepare_operation.finished_at.isnot(None),
            _json_value_present(prepare_operation.result),
            prepare_operation.result["status"].as_string() == "completed",
            prepare_operation.result["plan_id"].as_string() == ArchiveIntegrityRemediationPlan.id,
            prepare_operation.result["item_count"].as_integer()
            == ArchiveIntegrityRemediationPlan.item_count,
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    terminal_plan_audit = exists(
        select(AuditEvent.id)
        .where(
            AuditEvent.event_type.in_(
                tuple(
                    f"archive_integrity.remediation_{state}"
                    for state in TERMINAL_REMEDIATION_PLAN_STATES
                )
            ),
            AuditEvent.target_type == "archive_integrity_plan",
            AuditEvent.target_id == ArchiveIntegrityRemediationPlan.id,
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    return and_(
        ArchiveIntegrityRemediationPlan.expires_at <= current,
        ArchiveIntegrityRemediationPlan.apply_operation_id.is_(None),
        ArchiveIntegrityRemediationPlan.started_at.is_(None),
        ArchiveIntegrityRemediationPlan.finished_at.is_(None),
        _json_value_absent(ArchiveIntegrityRemediationPlan.result_summary),
        or_(
            ArchiveIntegrityRemediationPlan.state == "prepared",
            and_(
                ArchiveIntegrityRemediationPlan.state == "blocked",
                ArchiveIntegrityRemediationPlan.reason_code == "archive_integrity_plan_expired",
                ArchiveIntegrityRemediationPlan.retry_mode == "new_scan",
            ),
        ),
        ArchiveIntegrityRemediationPlan.item_count > 0,
        ArchiveIntegrityRemediationPlan.action_kind.in_(tuple(REMEDIATION_ACTION_OPERATION_TYPES)),
        item_count == ArchiveIntegrityRemediationPlan.item_count,
        distinct_item_indexes == ArchiveIntegrityRemediationPlan.item_count,
        minimum_item_index == 0,
        maximum_item_index == ArchiveIntegrityRemediationPlan.item_count - 1,
        ~unsafe_item,
        ~mismatched_item,
        matching_finding,
        exact_prepare_operation,
        exists(
            select(AuditEvent.id)
            .where(
                AuditEvent.event_type == "storage_operation.finished",
                AuditEvent.target_type == "storage_operation",
                AuditEvent.target_id == ArchiveIntegrityRemediationPlan.operation_id,
            )
            .correlate(ArchiveIntegrityRemediationPlan)
        ),
        exists(
            select(AuditEvent.id)
            .where(
                AuditEvent.event_type == "archive_integrity.remediation_plan_created",
                AuditEvent.target_type == "archive_integrity_plan",
                AuditEvent.target_id == ArchiveIntegrityRemediationPlan.id,
            )
            .correlate(ArchiveIntegrityRemediationPlan)
        ),
        ~terminal_plan_audit,
        ~_unbound_remediation_apply_operation_exists(dialect_name),
    )


def _remediation_plan_canonical_hash(
    plan: ArchiveIntegrityRemediationPlan,
    item: ArchiveIntegrityRemediationItem,
) -> str:
    canonical = {
        "schema_version": int(plan.schema_version),
        "plan_id": str(plan.id),
        "scan_id": str(plan.scan_id),
        "finding_id": str(plan.finding_id),
        "action_kind": str(plan.action_kind),
        "required_permission": str(plan.required_permission),
        "item_id": str(item.id),
        "item_index": int(item.item_index),
        "intended_mutation": str(item.intended_mutation),
        "evidence": dict(item.evidence or {}),
    }
    payload = json.dumps(
        canonical,
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _never_applied_plan_revalidates(
    db: Session,
    plan: ArchiveIntegrityRemediationPlan,
    items: list[ArchiveIntegrityRemediationItem],
    *,
    current: datetime,
    dialect_name: str,
) -> bool:
    if len(items) != int(plan.item_count or 0) or len(items) != 1:
        return False
    item = items[0]
    if _remediation_plan_canonical_hash(plan, item) != str(plan.canonical_hash):
        return False
    exact = (
        db.query(ArchiveIntegrityRemediationPlan.id)
        .filter(
            ArchiveIntegrityRemediationPlan.id == str(plan.id),
            _never_applied_plan_retirement_evidence(current, dialect_name=dialect_name),
        )
        .first()
    )
    if exact is None:
        return False
    return not remediation_apply_operation_candidates(db, plan)


def _remediation_plan_revalidates_for_retirement(
    db: Session,
    plan: ArchiveIntegrityRemediationPlan,
    items: list[ArchiveIntegrityRemediationItem],
    *,
    current: datetime,
    dialect_name: str,
) -> bool:
    terminal = (
        db.query(ArchiveIntegrityRemediationPlan.id)
        .filter(
            ArchiveIntegrityRemediationPlan.id == str(plan.id),
            _remediation_plan_retirement_evidence(current),
        )
        .first()
    )
    if terminal is not None:
        return True
    return _never_applied_plan_revalidates(
        db,
        plan,
        items,
        current=current,
        dialect_name=dialect_name,
    )


def _remediation_plan_retirement_evidence(current: datetime):
    terminal_item_states = tuple(TERMINAL_REMEDIATION_PLAN_STATES)
    item_count = (
        select(func.count(ArchiveIntegrityRemediationItem.id))
        .where(ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id)
        .correlate(ArchiveIntegrityRemediationPlan)
        .scalar_subquery()
    )
    nonterminal_item = exists(
        select(ArchiveIntegrityRemediationItem.id)
        .where(
            ArchiveIntegrityRemediationItem.plan_id == ArchiveIntegrityRemediationPlan.id,
            ArchiveIntegrityRemediationItem.state.notin_(terminal_item_states),
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    matching_finding = exists(
        select(ArchiveIntegrityFinding.id)
        .where(
            ArchiveIntegrityFinding.id == ArchiveIntegrityRemediationPlan.finding_id,
            ArchiveIntegrityFinding.scan_id == ArchiveIntegrityRemediationPlan.scan_id,
        )
        .correlate(ArchiveIntegrityRemediationPlan)
    )
    terminal_audit = or_(
        *(
            and_(
                ArchiveIntegrityRemediationPlan.state == state,
                exists(
                    select(AuditEvent.id)
                    .where(
                        AuditEvent.event_type == f"archive_integrity.remediation_{state}",
                        AuditEvent.target_type == "archive_integrity_plan",
                        AuditEvent.target_id == ArchiveIntegrityRemediationPlan.id,
                    )
                    .correlate(ArchiveIntegrityRemediationPlan)
                ),
            )
            for state in TERMINAL_REMEDIATION_PLAN_STATES
        )
    )
    return and_(
        ArchiveIntegrityRemediationPlan.state.in_(tuple(TERMINAL_REMEDIATION_PLAN_STATES)),
        ArchiveIntegrityRemediationPlan.finished_at.isnot(None),
        _json_value_present(ArchiveIntegrityRemediationPlan.result_summary),
        ArchiveIntegrityRemediationPlan.expires_at <= current,
        ArchiveIntegrityRemediationPlan.item_count > 0,
        item_count == ArchiveIntegrityRemediationPlan.item_count,
        ~nonterminal_item,
        matching_finding,
        _operation_terminal_evidence(
            ArchiveIntegrityRemediationPlan.operation_id,
            expected_status="completed",
        ),
        _operation_terminal_evidence(
            ArchiveIntegrityRemediationPlan.apply_operation_id,
            expected_status=ArchiveIntegrityRemediationPlan.state,
        ),
        exists(
            select(AuditEvent.id)
            .where(
                AuditEvent.event_type == "archive_integrity.remediation_plan_created",
                AuditEvent.target_type == "archive_integrity_plan",
                AuditEvent.target_id == ArchiveIntegrityRemediationPlan.id,
            )
            .correlate(ArchiveIntegrityRemediationPlan)
        ),
        terminal_audit,
    )


def _scan_terminal_audit_evidence():
    return or_(
        *(
            and_(
                ArchiveIntegrityScan.status == status,
                exists(
                    select(AuditEvent.id)
                    .where(
                        AuditEvent.event_type == f"archive_integrity.scan_{status}",
                        AuditEvent.target_type == "archive_integrity_scan",
                        AuditEvent.target_id == ArchiveIntegrityScan.id,
                    )
                    .correlate(ArchiveIntegrityScan)
                ),
            )
            for status in TERMINAL_SCAN_STATUSES
        )
    )


def _cleanup_old_integrity_generations_once(db: Session, *, current: datetime) -> int:
    try:
        coordinator = acquire_remediation_plan_coordinator(db)
    except StorageOperationConflict as exc:
        if str(exc.detail.get("reason_code") or "") == "archive_integrity_plan_transition_busy":
            db.rollback()
            return 0
        raise
    try:
        coordinator.assert_owned()
        dialect_name = str(db.get_bind().dialect.name)
        retireable_plan = or_(
            _remediation_plan_retirement_evidence(current),
            _never_applied_plan_retirement_evidence(current, dialect_name=dialect_name),
        )
        keep_scan = aliased(ArchiveIntegrityScan)
        latest_scan = aliased(ArchiveIntegrityScan)
        keep_ids = (
            select(keep_scan.id)
            .order_by(keep_scan.created_at.desc(), keep_scan.id.desc())
            .limit(SCAN_HISTORY_MAX_ROWS)
        )
        latest_id = (
            select(latest_scan.id)
            .order_by(latest_scan.created_at.desc(), latest_scan.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        protected_plan = exists(
            select(ArchiveIntegrityRemediationPlan.id)
            .where(
                ArchiveIntegrityRemediationPlan.scan_id == ArchiveIntegrityScan.id,
                ~retireable_plan,
            )
            .correlate(ArchiveIntegrityScan)
        )
        candidates = (
            db.query(ArchiveIntegrityScan)
            .filter(
                ArchiveIntegrityScan.status.in_(tuple(TERMINAL_SCAN_STATUSES)),
                ArchiveIntegrityScan.active_slot.is_(None),
                ArchiveIntegrityScan.finished_at.isnot(None),
                ArchiveIntegrityScan.id != latest_id,
                or_(
                    ArchiveIntegrityScan.finished_at < current - timedelta(days=SCAN_HISTORY_DAYS),
                    ~ArchiveIntegrityScan.id.in_(keep_ids),
                ),
                _operation_terminal_evidence(
                    ArchiveIntegrityScan.operation_id,
                    expected_status=ArchiveIntegrityScan.status,
                ),
                _scan_terminal_audit_evidence(),
                ~protected_plan,
            )
            .order_by(ArchiveIntegrityScan.finished_at.asc(), ArchiveIntegrityScan.id.asc())
            .with_for_update()
            .limit(SCAN_CLEANUP_BATCH)
            .all()
        )
        scan_ids = [str(row.id) for row in candidates]
        if not scan_ids:
            db.rollback()
            return 0

        plans = (
            db.query(ArchiveIntegrityRemediationPlan)
            .filter(ArchiveIntegrityRemediationPlan.scan_id.in_(scan_ids))
            .order_by(
                ArchiveIntegrityRemediationPlan.scan_id.asc(),
                ArchiveIntegrityRemediationPlan.id.asc(),
            )
            .with_for_update()
            .all()
        )
        plan_ids = [str(row.id) for row in plans]
        items = (
            db.query(ArchiveIntegrityRemediationItem)
            .filter(ArchiveIntegrityRemediationItem.plan_id.in_(plan_ids))
            .order_by(
                ArchiveIntegrityRemediationItem.plan_id.asc(),
                ArchiveIntegrityRemediationItem.item_index.asc(),
                ArchiveIntegrityRemediationItem.id.asc(),
            )
            .with_for_update()
            .all()
            if plan_ids
            else []
        )
        finding_ids = sorted({str(row.finding_id) for row in plans})
        if finding_ids:
            (
                db.query(ArchiveIntegrityFinding)
                .filter(ArchiveIntegrityFinding.id.in_(finding_ids))
                .order_by(ArchiveIntegrityFinding.id.asc())
                .with_for_update()
                .all()
            )

        items_by_plan: dict[str, list[ArchiveIntegrityRemediationItem]] = {}
        for item in items:
            items_by_plan.setdefault(str(item.plan_id), []).append(item)
        plans_by_scan: dict[str, list[ArchiveIntegrityRemediationPlan]] = {}
        for plan in plans:
            plans_by_scan.setdefault(str(plan.scan_id), []).append(plan)

        eligible_scan_ids: list[str] = []
        eligible_plan_ids: list[str] = []
        for scan_id in scan_ids:
            scan_plans = plans_by_scan.get(scan_id, [])
            if all(
                _remediation_plan_revalidates_for_retirement(
                    db,
                    plan,
                    items_by_plan.get(str(plan.id), []),
                    current=current,
                    dialect_name=dialect_name,
                )
                for plan in scan_plans
            ):
                eligible_scan_ids.append(scan_id)
                eligible_plan_ids.extend(str(plan.id) for plan in scan_plans)

        if not eligible_scan_ids:
            db.rollback()
            return 0
        coordinator.assert_owned()
        if eligible_plan_ids:
            db.query(ArchiveIntegrityRemediationItem).filter(
                ArchiveIntegrityRemediationItem.plan_id.in_(eligible_plan_ids)
            ).delete(synchronize_session=False)
            db.flush()
            deleted_plans = int(
                db.query(ArchiveIntegrityRemediationPlan)
                .filter(ArchiveIntegrityRemediationPlan.id.in_(eligible_plan_ids))
                .delete(synchronize_session=False)
                or 0
            )
            if deleted_plans != len(eligible_plan_ids):
                raise StorageOperationContractError("archive_integrity_history_plan_retirement_conflict")
            db.flush()

        deleted_scans = int(
            db.query(ArchiveIntegrityScan)
            .filter(ArchiveIntegrityScan.id.in_(eligible_scan_ids))
            .delete(synchronize_session=False)
            or 0
        )
        if deleted_scans != len(eligible_scan_ids):
            raise StorageOperationContractError("archive_integrity_history_scan_retirement_conflict")
        if dialect_name == "sqlite":
            db.commit()
            coordinator.assert_owned()
        else:
            coordinator.assert_owned()
            db.commit()
        return deleted_scans
    finally:
        coordinator.close()


def cleanup_old_integrity_generations(db: Session, *, now: datetime | None = None) -> int:
    current = now or database_now(db)
    for attempt in range(2):
        try:
            return _cleanup_old_integrity_generations_once(db, current=current)
        except IntegrityError:
            db.rollback()
            db.expire_all()
            if attempt:
                raise
        except Exception:
            db.rollback()
            raise
    return 0


def legacy_reconciliation_summary(db: Session) -> dict[str, Any]:
    latest = latest_integrity_summary_for_status(db)
    return {
        "mode": "durable_latest_scan",
        "status": latest["status"],
        "scan_id": latest["scan_id"],
        "last_checked_at": latest["last_checked_at"],
        "counts": dict(latest["category_counts"]),
        "problem_count": int(latest["problem_count"]),
        "problem_file_count": int(latest["problem_file_count"]),
        "cleanup_candidate_count": 0,
        "evidence_status": latest["evidence_status"],
        "active": bool(latest["active"]),
        "compatibility": "durable_scan_required",
        "mutated": False,
    }
