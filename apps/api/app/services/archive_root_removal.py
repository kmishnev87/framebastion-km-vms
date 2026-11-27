"""Coordinate confirmed camera reassignment and safe retirement of one archive root."""
from __future__ import annotations

import hashlib
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import func, or_

from app.core.permissions import user_has_permission
from app.db.session import SessionLocal
from app.models.archive_migration import ArchiveMigrationPlan
from app.models.camera import Camera
from app.models.recording import ArchiveRoot, RecordingSegment
from app.models.storage_operation import StorageOperation
from app.models.user import User
from app.services.archive_root_activation import (
    ArchiveRootMutationConflict, archive_root_activation_public_status, archive_root_mutation_guard,
)
from app.services.audit_log import create_event
from app.services.camera_archive_placement import (
    REMOVAL_ASSIGNMENT, archive_target_status, current_default_id, set_removal_assignment, target_catalog,
)
from app.services.migration_contracts import (
    ACTIVE_JOB_STATES, ELIGIBLE_SEGMENT_STATUSES, PLAN_TERMINAL_STATUSES, RECENT_WRITE_WINDOW,
)
from app.services.recording_storage import INTERRUPTED_ARCHIVE_ROOT_DELETION, archive_root_host_display_path
from app.services.recorder_runtime_status import current_recording_jobs
from app.services.storage_filesystem import archive_roots_overlap
from app.services.storage_operations_foundation import ACTIVE_OPERATION_STATUSES, database_now, safe_reason_code


REMOVING = "removal_pending"
PARTIAL_ROOT_STATES = frozenset({"partial_deletion", "partial_cleanup", "partial_finalization"})
REQUEST_KEY = "confirmed_removal_v1"
DELETE_PROGRESS_KEY = "confirmed_root_deletion_v1"
INTERRUPTED_DELETE = INTERRUPTED_ARCHIVE_ROOT_DELETION
RECHECK_AFTER = timedelta(seconds=8)
REQUEST_TIMEOUT = timedelta(hours=26)


def removal_request(root):
    value = (root.retirement_cleanup_result or {}).get(REQUEST_KEY)
    return value if isinstance(value, dict) else None


def partial_receipt(request, reason):
    """Persist the terminal receipt in the same commit as partial retirement."""
    return {REQUEST_KEY: {**request, "status": "partial",
                          "reason": safe_reason_code(reason, fallback="archive_root_removal_failed")}} if request else {}


def start_deletion_progress(root, operation_id):
    root.retirement_cleanup_result = {**(root.retirement_cleanup_result or {}),
                                      DELETE_PROGRESS_KEY: {"operation_id": operation_id, "confirmed_deleted_count": 0}}


def mark_deletion_progress(root, operation_id):
    previous = root.retirement_cleanup_result or {}
    progress = previous.get(DELETE_PROGRESS_KEY) or {}
    if root.retirement_operation_id == operation_id and progress.get("operation_id") == operation_id:
        root.retirement_cleanup_result = {**previous, DELETE_PROGRESS_KEY: {
            **progress, "confirmed_deleted_count": int(progress["confirmed_deleted_count"]) + 1}}


def _root(db, root_id):
    root = db.get(ArchiveRoot, root_id)
    if not root:
        raise HTTPException(404, detail={"error": "archive_root_not_found"})
    return root


def _bound_cameras(db, root, *, lock=False):
    assigned = Camera.recording_archive_root_id == root.id
    if root.is_active:
        assigned = or_(assigned, Camera.recording_archive_root_id.is_(None))
    query = db.query(Camera).filter(Camera.deleted_at.is_(None), assigned).order_by(Camera.id)
    return (query.with_for_update().populate_existing() if lock else query).all()


def root_recordings(db, root_id):
    return db.query(RecordingSegment).filter(
        RecordingSegment.archive_root_id == root_id, RecordingSegment.deleted_at.is_(None),
        RecordingSegment.status != "deleted",
    )


def recording_scope(db, root_id):
    """Hash the exact set, independent of a segment's transition to finalized."""
    ids = root_recordings(db, root_id).with_entities(RecordingSegment.id).order_by(RecordingSegment.id).yield_per(1000)
    return exact_recording_scope(segment_id for (segment_id,) in ids)


def exact_recording_scope(ids):
    digest = hashlib.sha256()
    count = 0
    for segment_id in ids:
        digest.update(f"{segment_id}\n".encode("ascii"))
        count += 1
    return count, digest.hexdigest()


def _scope_hash(root, cameras, digest):
    return hashlib.sha256(repr((root.id, root.physical_identity, root.root_path, bool(root.is_active),
                                 tuple(camera.id for camera in cameras), digest)).encode("utf-8")).hexdigest()


def _selectable(db, source, target):
    return (target.id != source.id and target.retired_at is None and not target.retirement_status
            and not archive_roots_overlap(source, target)
            and archive_target_status(target, current_default_id(db))["writable"])


def preview_removal(db, root_id, actor):
    root = _root(db, root_id)
    if root.retired_at is not None:
        raise HTTPException(404, detail={"error": "archive_root_not_found"})
    cameras = _bound_cameras(db, root)
    count, digest = recording_scope(db, root.id)
    catalog = target_catalog(db, actor)["items"]
    eligible = {item["id"] for item in catalog if item["writable"] and item["id"] != root.id}
    # Show only roots to which the backend can actually send writes.
    choices = [item for item in catalog if item["id"] in eligible and not archive_roots_overlap(root, db.get(ArchiveRoot, item["id"]))]
    return {"root_id": root.id, "path": archive_root_host_display_path(root),
            "cameras": [{"id": camera.id, "name": camera.name} for camera in cameras],
            "recording_count": count, "requires_target": bool(root.is_active or cameras),
            "requires_delete_reconfirmation": root.retirement_problem == INTERRUPTED_DELETE,
            "targets": [{"id": item["id"], "path": item["path"]} for item in choices],
            "scope_hash": _scope_hash(root, cameras, digest),
            "operation": public_removal(db, root.id, root.retirement_operation_id)
            if root.retirement_status == REMOVING else None}


def public_removal(db, root_id, operation_id):
    root = _root(db, root_id)
    # A restarted coordinator or a later attempt must not make an old receipt
    # report the outcome of a different operation.
    if root.retirement_operation_id == operation_id:
        request = removal_request(root)
        if root.retired_at is not None:
            response = {"id": operation_id, "root_id": root_id, "status": "completed"}
            if request:
                response.update(_public_progress(db, root, request))
            return response
        if request:
            # Recover receipts stored by older code, or read during a restart
            # between the committed partial result and the outer worker reply.
            if root.retirement_status in PARTIAL_ROOT_STATES:
                request = partial_receipt(request, root.retirement_problem or request.get("reason"))[REQUEST_KEY]
            return {"id": operation_id, "root_id": root_id, "mode": request["mode"],
                    "status": request["status"], "reason": request.get("reason"),
                    **_public_progress(db, root, request)}
    operation = db.get(StorageOperation, operation_id) if operation_id else None
    if operation and operation.operation_type == "archive_root_delete" and root_id in (operation.scope or {}).get("root_ids", ()):
        if root.retirement_operation_id == operation_id and root.retirement_problem == INTERRUPTED_DELETE:
            return {"id": operation_id, "root_id": root_id, "status": "partial", "reason": INTERRUPTED_DELETE,
                    "deletion": (root.retirement_cleanup_result or {}).get("deletion_progress")}
        return {"id": operation_id, "root_id": root_id, "status": operation.status, "reason": operation.reason_code,
                **({"deletion": (operation.result or {}).get("deletion")}
                   if operation.reason_code == INTERRUPTED_DELETE else {})}
    raise HTTPException(404, detail={"error": "archive_root_removal_not_found"})


def _move_plan(db, root, request):
    if request["mode"] != "move":
        return None
    return db.query(ArchiveMigrationPlan).filter(
        ArchiveMigrationPlan.idempotency_key == root.retirement_operation_id,
        ArchiveMigrationPlan.actor_user_id == request["actor_id"],
        ArchiveMigrationPlan.source_root_id == root.id,
        ArchiveMigrationPlan.target_root_id == request["target"],
    ).one_or_none()


def _public_progress(db, root, request):
    plan = _move_plan(db, root, request)
    assignments = request.get("assignment_result")
    if assignments is None:
        ids = request.get("camera_ids", [])
        assignments = {"redirected": ids, "restored": [], "unchanged": [], "restore_unavailable": []}
        if ids and request.get("status") == "partial":
            # A partially retired root is not safe for writing. Do not return
            # cameras here or touch manually changed destinations.
            cameras = {camera.id: camera for camera in db.query(Camera).filter(Camera.id.in_(ids)).all()}
            redirected = [identifier for identifier in ids if (camera := cameras.get(identifier))
                          and camera.deleted_at is None and camera.recording_archive_root_id == request["target"]
                          and (camera.recording_storage_state or {}).get(REMOVAL_ASSIGNMENT) == root.retirement_operation_id]
            assignments = {"redirected": redirected, "restored": [],
                           "unchanged": [identifier for identifier in ids if identifier not in redirected],
                           "restore_unavailable": redirected}
    return {"assignments": assignments, "deletion": request.get("deletion_progress"),
            "archive_move": {"status": plan.status, "moved_count": int(plan.completed_count or 0),
                             "planned_count": int(plan.item_count or 0), "cleanup_pending": bool(plan.cleanup_pending)} if plan else None}


def start_removal(db, root_id, payload, actor):
    operation_id = f"retire-{payload.request_id.hex}"
    target_id = payload.target_root_id
    try:
        with archive_root_mutation_guard("archive_root_removal"):
            root = _root(db, root_id)
            if root.retirement_operation_id == operation_id:
                request = removal_request(root)
                if request and any(request.get(key) != value for key, value in (
                    ("mode", payload.mode), ("target", target_id), ("scope_hash", payload.scope_hash), ("actor_id", actor.id),
                )):
                    raise HTTPException(409, detail={"error": "archive_root_removal_changed"})
                return public_removal(db, root_id, operation_id)
            locked_cameras = _bound_cameras(db, root, lock=True)
            roots = {row.id: row for row in db.query(ArchiveRoot).filter(
                ArchiveRoot.id.in_([value for value in (root_id, target_id) if value]),
            ).order_by(ArchiveRoot.id).with_for_update().populate_existing().all()}
            root = roots[root_id]
            if root.retired_at is not None or root.retirement_status in {REMOVING, "deleting"}:
                raise HTTPException(409, detail={"error": "archive_root_removal_in_progress"})
            if any(removal_request(other) and other.retirement_status == REMOVING
                   and removal_request(other).get("target") == root_id
                   for other in db.query(ArchiveRoot).filter(ArchiveRoot.retirement_status == REMOVING)):
                raise HTTPException(409, detail={"error": "archive_root_removal_target_in_use"})
            cameras = _bound_cameras(db, root)
            if [camera.id for camera in locked_cameras] != [camera.id for camera in cameras]:
                raise HTTPException(409, detail={"error": "archive_root_removal_changed"})
            count, digest = recording_scope(db, root.id)
            if payload.scope_hash != _scope_hash(root, cameras, digest) or payload.recording_count != count:
                raise HTTPException(409, detail={"error": "archive_root_removal_changed"})
            target = roots.get(target_id)
            if (root.is_active or cameras or payload.mode == "move") and target is None:
                raise HTTPException(409, detail={"error": "archive_root_removal_target_required"})
            if target is not None and not _selectable(db, root, target):
                raise HTTPException(409, detail={"error": "camera_archive_target_unavailable"})
            if payload.mode == "delete" and count and not payload.confirm_delete:
                raise HTTPException(409, detail={"error": "archive_root_removal_delete_confirmation_required"})
            target_id = target.id if target else None
            now = database_now(db)
            request = {"mode": payload.mode, "scope_hash": payload.scope_hash, "records": digest,
                       "count": count, "target": target_id, "actor_id": actor.id,
                       "camera_ids": [camera.id for camera in cameras], "status": "queued",
                       "assignments_before": {str(camera.id): camera.recording_archive_root_id for camera in cameras},
                       "at": now.isoformat(), "switch_base": bool(root.is_active)}
            if root.retirement_problem == INTERRUPTED_DELETE:
                request["interrupted_deletion"] = True
            root.retirement_status = REMOVING
            root.retirement_operation_id = operation_id
            root.retirement_problem = None
            root.retirement_cleanup_result = {REQUEST_KEY: request}
            for camera in cameras:
                camera.recording_archive_root_id = target_id
                set_removal_assignment(camera, operation_id)
            event = create_event(
                db=db, actor=actor, category="storage", event_type="archive_root.removal_requested",
                message_ru="Запрошено отключение папки архива", message_en="Archive folder removal requested",
                target_type="archive_root", target_id=root.id, target_name=root.label,
                metadata={"operation_id": operation_id, "target_root_id": target_id, "mode": payload.mode,
                          "camera_ids": request["camera_ids"], "recording_count": count}, commit=False,
            )
            if event is None:
                raise RuntimeError("archive_root_removal_audit_failed")
            db.commit()
            return public_removal(db, root_id, operation_id)
    except ArchiveRootMutationConflict as exc:
        raise HTTPException(409, detail=exc.blocker) from exc


def _source_busy(db, root, request, now):
    scope = root_recordings(db, root.id)
    if scope.filter(RecordingSegment.status.in_(("starting", "writing", "stopping", "restarting"))).limit(1).first():
        return True
    jobs = [writer for writer in current_recording_jobs(db).values() if writer.state in ACTIVE_JOB_STATES]
    if jobs and scope.filter(RecordingSegment.job_id.in_([writer.id for writer in jobs])).limit(1).first():
        return True
    # The Recorder might be closing a writer that has not indexed its first
    # segment yet. Look only at current-instance jobs predating the choice.
    admitted = datetime.fromisoformat(request["at"])
    for writer in jobs:
        if writer.camera_id in request["camera_ids"] and writer.started_at <= admitted and not db.query(
                RecordingSegment.id).filter(RecordingSegment.job_id == writer.id).limit(1).first():
            return True
    if request["mode"] == "move":
        return scope.filter(RecordingSegment.status.in_(tuple(ELIGIBLE_SEGMENT_STATUSES)),
            func.coalesce(RecordingSegment.updated_at, RecordingSegment.finalized_at,
                          RecordingSegment.created_at, RecordingSegment.started_at) > now - RECENT_WRITE_WINDOW).limit(1).first() is not None
    return False


def _restore_assignments(db, root, request):
    before = request.get("assignments_before") or {}
    result = {"redirected": [], "restored": [], "unchanged": [], "restore_unavailable": []}
    if not before:
        return result
    operation_id = root.retirement_operation_id
    # Match the admission lock order (camera rows, then root mutation).
    # Do not autoflush the pending retirement-status change first.
    with db.no_autoflush:
        cameras = {str(camera.id): camera for camera in db.query(Camera).filter(
            Camera.id.in_(request["camera_ids"])).order_by(Camera.id).with_for_update().populate_existing().all()}
    current_default = current_default_id(db)
    can_restore = (root.retired_at is None and not root.retirement_status
                   and archive_target_status(root, current_default)["writable"])
    for key, previous in before.items():
        camera = cameras.get(key)
        state = (camera.recording_storage_state or {}) if camera else {}
        if (not camera or camera.deleted_at is not None or camera.status == "deleting"
                or camera.recording_archive_root_id != request["target"] or state.get(REMOVAL_ASSIGNMENT) != operation_id):
            result["unchanged"].append(int(key))
            continue
        if not can_restore:
            result["restore_unavailable"].append(camera.id)
            result["redirected"].append(camera.id)
        else:
            # If activation already changed the default, NULL would send this
            # camera back to the failed target, not its former location.
            camera.recording_archive_root_id = None if previous is None and current_default == root.id else root.id
            result["restored"].append(camera.id)
        set_removal_assignment(camera)
    return result


def _fail(db, root, request, reason):
    from app.services.archive_migration import ArchiveMigrationBlocked, cancel_migration_plan

    reason = safe_reason_code(reason) or "archive_root_removal_failed"
    plan = _move_plan(db, root, request)
    if plan and plan.status not in PLAN_TERMINAL_STATUSES:
        owner = db.get(User, request["actor_id"])
        if owner and owner.is_active:
            try:
                # Cancel only pending work. The migration owns in-flight items
                # and keeps history/bytes already switched on the new volume.
                cancel_migration_plan(db, actor=owner, plan_id=plan.id)
            except ArchiveMigrationBlocked:
                db.rollback()  # Domain rejection does not prevent restoring recording.
    root.retirement_problem = reason
    if root.retirement_status == REMOVING:
        if request.get("interrupted_deletion"):
            root.retirement_status = "partial_deletion"
            root.retirement_problem = INTERRUPTED_DELETE
        else:
            root.retirement_status = None  # Preserve the archive and let the operator try again.
    assignments = _restore_assignments(db, root, request)
    root.retirement_cleanup_result = {**(root.retirement_cleanup_result or {}),
                                      REQUEST_KEY: {**request, "status": "blocked", "reason": reason,
                                                    "assignment_result": assignments}}
    create_event(db=db, actor=None, category="storage", event_type="archive_root.removal_blocked", severity="warning",
                 message_ru="Папка архива не отключена", message_en="Archive folder was not removed",
                 target_type="archive_root", target_id=root.id, target_name=root.label,
                 metadata={"operation_id": root.retirement_operation_id, "reason": reason, "assignments": assignments}, commit=False)
    db.commit()
    return True


def _step(db, root, request, assert_owned):
    from app.routers.storage import _execute_archive_root_delete, _schedule_archive_root_activation, ArchiveRootDeleteRequest
    from app.services.archive_migration import queue_migration_apply, request_migration_plan

    actor = db.get(User, request["actor_id"])
    if actor is None or not actor.is_active or not all(user_has_permission(actor.role, permission) for permission in (
            "manage_settings", "manage_cameras", "delete_recordings")):
        return _fail(db, root, request, "archive_root_removal_permission_lost")
    now = database_now(db)
    elapsed = now - datetime.fromisoformat(request["at"])
    if elapsed > REQUEST_TIMEOUT:
        return _fail(db, root, request, "archive_root_removal_expired")
    target_id, operation_id = request["target"], root.retirement_operation_id
    if target_id and not _selectable(db, root, _root(db, target_id)):
        return _fail(db, root, request, "camera_archive_target_unavailable")
    if elapsed < RECHECK_AFTER or _source_busy(db, root, request, now):
        return False
    if _bound_cameras(db, root):
        return _fail(db, root, request, "archive_root_removal_changed")
    if request["switch_base"]:
        activation_id = f"base-{operation_id}"
        state = archive_root_activation_public_status()
        if state.get("operation_id") == activation_id:
            if state.get("status") not in {"completed", "queued", "running"}:
                return _fail(db, root, request, state.get("reason_code") or "archive_root_removal_base_switch_failed")
            if state.get("status") != "completed":
                return False
            if root.is_active or current_default_id(db) != target_id:
                return _fail(db, root, request, "archive_root_removal_base_switch_failed")
        elif root.is_active:
            assert_owned()
            _schedule_archive_root_activation(target_id, db, actor, operation_id=activation_id)
            return True
        else:
            return _fail(db, root, request, "archive_root_removal_base_switch_failed")
    count, digest = recording_scope(db, root.id)
    if request["mode"] == "move":
        plan = _move_plan(db, root, request)
        if plan is None and count:
            assert_owned()
            request_migration_plan(db, actor=actor, source_root_id=root.id, target_root_id=target_id,
                                   idempotency_key=operation_id)
            return True
        if plan is not None:
            if plan.status == "ready" and not plan.excluded_count:
                assert_owned()
                queue_migration_apply(db, actor=actor, plan_id=plan.id, expected_hash=plan.canonical_hash,
                                      idempotency_key=operation_id)
                return True
            if plan.status == "ready_with_exclusions" or plan.status in PLAN_TERMINAL_STATUSES - {"completed"}:
                return _fail(db, root, request, plan.reason_code or "archive_root_removal_move_incomplete")
            if plan.status != "completed":
                return False
            if count or plan.cleanup_pending or plan.excluded_count:
                return _fail(db, root, request, "archive_root_removal_move_incomplete")
    elif count != request["count"] or digest != request["records"]:
        return _fail(db, root, request, "archive_root_removal_changed")
    # Use the same installer-owned removal and deletion worker/leases as the
    # old path. The final guarded pass is also given an exact count and hash;
    # under a move instruction it is only ever allowed to retire an empty root.
    assert_owned()
    _execute_archive_root_delete(root.id, ArchiveRootDeleteRequest(confirm=True, operation_id=operation_id),
                                 db, actor, coordinated_scope=(count, digest))
    if root.retired_at is not None and request.get("camera_ids"):
        # A finished operation no longer owns the current folder selection.
        result = {"redirected": [], "restored": [], "unchanged": [], "restore_unavailable": []}
        for camera in db.query(Camera).filter(Camera.id.in_(request["camera_ids"])).order_by(Camera.id).with_for_update().populate_existing():
            if (camera.deleted_at is None and camera.recording_archive_root_id == target_id
                    and (camera.recording_storage_state or {}).get(REMOVAL_ASSIGNMENT) == operation_id):
                set_removal_assignment(camera)
                result["redirected"].append(camera.id)
            else:
                result["unchanged"].append(camera.id)
        root.retirement_cleanup_result = {**(root.retirement_cleanup_result or {}),
                                          REQUEST_KEY: {**request, "assignment_result": result}}
        db.commit()
    return True


def _recover_interrupted_deletion(db, root_id, operation_id, assert_owned):
    """End an abandoned destructive phase without touching its files.

    A file may have been unlinked just before a crash with no metadata
    commit. No hash or apparent file absence authorizes another unlink.
    """
    with archive_root_mutation_guard("archive_root_delete_recovery"):
        assert_owned()
        root = (db.query(ArchiveRoot).filter(ArchiveRoot.id == root_id)
                .with_for_update().populate_existing().one_or_none())
        if not root or root.retired_at is not None or root.retirement_status != "deleting" or root.retirement_operation_id != operation_id:
            return False
        now = database_now(db)
        operation = (db.query(StorageOperation).filter(StorageOperation.id == operation_id)
                     .with_for_update().populate_existing().one_or_none()) if operation_id else None
        if operation is not None:
            if operation.operation_type != "archive_root_delete" or root_id not in (operation.scope or {}).get("root_ids", []):
                return False
            if operation.status in ACTIVE_OPERATION_STATUSES and operation.lease_expires_at and operation.lease_expires_at > now:
                return False
        elif root.updated_at and now - root.updated_at < RECHECK_AFTER:
            # Older installations may not have recorded a lifecycle row.
            return False

        previous = root.retirement_cleanup_result or {}
        progress = previous.get(DELETE_PROGRESS_KEY) or {}
        confirmed = progress.get("confirmed_deleted_count") if progress.get("operation_id") == operation_id else None
        remaining = root_recordings(db, root_id).count()
        deletion = {"confirmed_deleted_count": confirmed, "remaining_count": remaining,
                    "requires_confirmation": True}
        request = removal_request(root)
        root.retirement_status = "partial_deletion"
        root.retirement_problem = INTERRUPTED_DELETE
        root.retirement_cleanup_result = {**previous, "reason": INTERRUPTED_DELETE, "deletion_progress": deletion,
                                          **partial_receipt({**request, "deletion_progress": deletion} if request else None,
                                                            INTERRUPTED_DELETE)}
        root.updated_at = now
        if operation is not None and operation.status in ACTIVE_OPERATION_STATUSES | {"blocked", "failed"}:
            operation.status = "partial"
            operation.reason_code = INTERRUPTED_DELETE
            operation.finished_at = now
            operation.updated_at = now
            operation.lease_expires_at = None
            operation.retry_allowed = False  # Must start with a newly confirmed exact scope.
            operation.cancel_allowed = False
            operation.next_action = "close"
            operation.revision = int(operation.revision or 0) + 1
            operation.result = {"status": "partial", "reason": INTERRUPTED_DELETE, "deletion": deletion}
        create_event(db=db, actor=None, category="storage", event_type="archive_root.delete_interrupted",
                     severity="warning", message_ru="Удаление записей прервано; остаток требует нового подтверждения",
                     message_en="Recording deletion interrupted; confirm the remaining recordings separately",
                     target_type="archive_root", target_id=root_id, target_name=root.label,
                     metadata={"operation_id": operation_id, **deletion}, commit=False)
        db.commit()
        return True


def process_one_removal(assert_owned):
    """Run in the existing archive worker, with no new timer or worker pool."""
    from app.services.archive_migration import ArchiveMigrationBlocked
    from app.services.storage_operation_conflicts import StorageOperationConflict

    with SessionLocal() as db:
        roots = db.query(ArchiveRoot).filter(ArchiveRoot.retired_at.is_(None),
            ArchiveRoot.retirement_status.in_((REMOVING, "deleting"))).order_by(
            ArchiveRoot.updated_at, ArchiveRoot.id).limit(32).all()
        for root in roots:
            request = removal_request(root)
            if root.retirement_status != "deleting" and (not request or request.get("status") != "queued"):
                continue
            root_id = root.id
            operation_id = root.retirement_operation_id
            try:
                if root.retirement_status == "deleting":
                    if _recover_interrupted_deletion(db, root_id, operation_id, assert_owned):
                        return True
                    db.rollback()
                    continue
                if _step(db, root, request, assert_owned):
                    return True
            except (ArchiveRootMutationConflict, StorageOperationConflict):
                db.rollback()
            except (ArchiveMigrationBlocked, HTTPException) as exc:
                db.rollback()
                detail = exc.detail if isinstance(exc, HTTPException) else exc.reason_code
                if isinstance(detail, dict) and detail.get("status") == "partial":
                    committed_root = db.get(ArchiveRoot, root_id)
                    if (committed_root and committed_root.retirement_operation_id == operation_id
                            and committed_root.retirement_status in PARTIAL_ROOT_STATES):
                        return True  # The inner operation already persisted the terminal receipt.
                reason = safe_reason_code(detail, fallback="archive_root_removal_failed")
                if reason in {"archive_root_mutation_conflict", "archive_root_operation_in_progress",
                              "destructive_scope_conflict", "storage_operation_conflict",
                              "archive_root_activation_already_running", "active_recording_jobs",
                              "active_recorder_write_conflict", "archive_root_delete_active_writes_blocked",
                              "already_running"}:
                    continue
                root = db.get(ArchiveRoot, root_id)
                if root and root.retired_at is None:
                    return _fail(db, root, request, reason)
        return False
