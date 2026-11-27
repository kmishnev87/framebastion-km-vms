"""Process-local post-commit wakeups; durable work always remains in the database."""
from threading import Event
from uuid import uuid4

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.models.archive_integrity import ArchiveIntegrityRemediationPlan, ArchiveIntegrityScan
from app.models.archive_migration import ArchiveMigrationPlan
from app.models.recording import ArchiveRoot
from app.models.storage_operation import StorageOperation
from app.services.migration_contracts import MIGRATION_OPERATION_TYPE, PLAN_READY_STATUSES


migration_wake = Event()
integrity_wake = Event()
_WAKE_KEY = "archive_workers_wake_after_commit"
_MIGRATION_ACTIVITY_KEY = "archive_migration_activity_after_commit"
_revision = uuid4().hex


def migration_activity_revision() -> str:
    return _revision


def wait_for_work(wake: Event, stop: Event, timeout: float) -> tuple[bool, bool]:
    signaled = wake.wait(timeout)
    # A commit racing with clear is visible to the very next database probe.
    signaled = wake.is_set() or signaled
    wake.clear()
    return stop.is_set(), signaled


@event.listens_for(Session, "after_flush")
def _stage_wakeup(db, _context):
    def changed(row, *fields):
        state = inspect(row)
        return state.pending or any(state.attrs[field].history.has_changes() for field in fields)

    for row in db.new.union(db.dirty):
        wake = None
        if isinstance(row, ArchiveMigrationPlan):
            if (row.status == "building" or (row.selected_camera_id is not None and row.status in PLAN_READY_STATUSES)) and changed(row, "status"):
                wake = migration_wake
        elif isinstance(row, ArchiveRoot):
            if row.retirement_status in {"removal_pending", "deleting"} and changed(row, "retirement_status", "retirement_cleanup_result"):
                wake = migration_wake
        elif isinstance(row, ArchiveIntegrityScan):
            if row.active_slot == "global" and row.status in {"queued", "interrupted", "cancel_requested"} and changed(row, "status", "active_slot"):
                wake = integrity_wake
        elif isinstance(row, ArchiveIntegrityRemediationPlan):
            if (row.apply_operation_id is not None or row.state == "terminal_pending") and changed(row, "apply_operation_id", "state"):
                wake = integrity_wake
        elif isinstance(row, StorageOperation):
            if changed(row, "status"):
                if row.operation_type == MIGRATION_OPERATION_TYPE:
                    if row.status in {"queued", "cancel_requested"}:
                        wake = migration_wake
                    if row.status not in {None, "prepared"}:
                        db.info[_MIGRATION_ACTIVITY_KEY] = True
                if (row.operation_type.startswith("integrity_") or row.operation_type == "orphan_file_cleanup") and row.status in {"queued", "cancel_requested"}:
                    wake = integrity_wake
        if wake is not None:
            db.info.setdefault(_WAKE_KEY, set()).add(wake)


@event.listens_for(Session, "after_commit")
def _wake_committed_workers(db):
    global _revision
    if not db.in_nested_transaction():
        for wake in db.info.pop(_WAKE_KEY, ()):
            wake.set()
        if db.info.pop(_MIGRATION_ACTIVITY_KEY, False):
            _revision = uuid4().hex
            from app.services.camera_events import notify_migration_watchers
            notify_migration_watchers()


@event.listens_for(Session, "after_rollback")
def _discard_rolled_back_wakeup(db):
    if not db.in_nested_transaction():
        db.info.pop(_WAKE_KEY, None)
        db.info.pop(_MIGRATION_ACTIVITY_KEY, None)
