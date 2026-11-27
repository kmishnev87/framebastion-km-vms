"""Small transactionally updated version for the archive list and its totals."""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, timedelta

from sqlalchemy import case, event, inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import NO_VALUE

from app.models.camera import Camera
from app.models.recording import ArchiveRoot, RecordingSegment
from app.models.storage_operation import StorageWorkSignal
from app.models.system_settings import SystemSettings


CATALOG_SIGNAL = "recordings_catalog_revision"
CATALOG_SCOPE = "catalog"
# Bounded namespaces; a collision can cause an extra refresh, never a false
# match. Keep these formulas in sync with recorder_core.segment_accounting.
_CAMERA_SLOTS = 4096
_DAY_SLOTS = 4096
_CAMERA_DAY_SLOTS = 65536
CATALOG_EXCLUDED_INTEGRITY = frozenset({
    "missing_file", "orphan_metadata", "orphan_file", "pre_metadata_km_vms_file",
    "legacy_archive_file", "foreign_file", "unknown_file", "zero_size_file",
    "partial_file", "corrupted_file", "stale_writing_segment", "invalid_path",
    "path_outside_storage", "unreadable_file",
})
CATALOG_FIELDS = (
    "camera_id", "camera_name_snapshot", "camera_folder_snapshot",
    "started_at", "ended_at", "size_bytes", "status", "deleted_at",
    "ownership", "source", "relative_path", "integrity_status",
    "archive_root_id", "reconciliation_status", "reconciliation_checked_at",
)


def _catalog_changed(row, *, new_or_deleted=False):
    state = inspect(row)
    if isinstance(row, SystemSettings):
        return not state.pending and (new_or_deleted or state.attrs.timezone.history.has_changes())
    if isinstance(row, Camera):
        # A physical delete can cascade recordings; names affect legacy filters.
        return not state.pending and (new_or_deleted or any(
            state.attrs[field].history.has_changes() for field in ("name", "storage_folder_name", "deleted_at")
        ))
    if isinstance(row, ArchiveRoot):
        # A legacy root deletion can clear archive_root_id through its FK.
        return new_or_deleted and not state.pending
    if not isinstance(row, RecordingSegment):
        return False
    status = state.attrs.status
    history = status.history
    if status.loaded_value in ("finalized", "ready") or any(value in ("finalized", "ready") for value in history.deleted):
        return new_or_deleted or any(state.attrs[field].history.has_changes() for field in CATALOG_FIELDS)
    projection_fields = ("deleted_at", "ownership", "source")
    if any(state.attrs[field].history.has_changes() for field in projection_fields):
        return not state.pending or bool(row.deleted_at or row.ownership not in (None, "KM VMS") or row.source not in (None, "recorder"))
    if new_or_deleted and (not state.pending or row.deleted_at is not None):
        # An expired instance needn't expose whether it was a tombstone or
        # foreign metadata; a physical delete is a broad enough exceptional case.
        return True
    if state.pending:
        return False
    # An expired attribute set in a flush can have no old value in the history.
    # In that case conservatively invalidate, rather than miss an old final row.
    if not isinstance(status.loaded_value, str) or (history.has_changes() and not history.deleted):
        return new_or_deleted or any(state.attrs[field].history.has_changes() for field in CATALOG_FIELDS)
    return False


def _camera_scope(camera_id):
    return f"camera:{camera_id % _CAMERA_SLOTS}"


def _day_scope(day):
    return f"day:{day.toordinal() % _DAY_SLOTS}"


def _camera_day_scope(camera_id, day):
    return f"camera-day:{(camera_id * 1019 + day.toordinal()) % _CAMERA_DAY_SLOTS}"


def _segment_revision_scopes(row):
    state = inspect(row)

    def values(field):
        attr = state.attrs[field]
        history = attr.history
        if attr.loaded_value is NO_VALUE or (
            history.has_changes() and not history.deleted and not state.pending
        ):
            return None  # An expired old value makes the affected set unknown.
        return (attr.loaded_value, *history.deleted)

    cameras = values("camera_id")
    starts = values("started_at")
    if not cameras or not starts or any(type(camera) is not int for camera in cameras) or any(
        not isinstance(instant, datetime) for instant in starts
    ):
        return None
    days = {instant.date() for instant in starts}
    return ({_camera_scope(camera) for camera in cameras}
            | {_day_scope(day) for day in days}
            | {_camera_day_scope(camera, day) for camera in cameras for day in days})


def catalog_read_scopes(*, camera_id=None, camera_name=None, storage_from=None, storage_to=None):
    """The archive predicate uses the segment start, not its end or display zone."""
    if camera_id is None and camera_name:
        return ()  # Legacy names also match retained historical snapshots.
    if storage_from is not None and storage_to is not None and storage_from < storage_to:
        first = storage_from.date()
        last = (storage_to - timedelta(microseconds=1)).date()
        days = (last - first).days + 1
        if days <= 8:
            buckets = (date.fromordinal(first.toordinal() + index) for index in range(days))
            if camera_id is not None:
                return tuple(sorted({_camera_day_scope(camera_id, day) for day in buckets}))
            return tuple(sorted({_day_scope(day) for day in buckets}))
    return (_camera_scope(camera_id),) if camera_id is not None else ()


@event.listens_for(Session, "after_flush")
def _revise_archive_catalog(db, _context):
    changed = [row for row in db.new.union(db.deleted) if _catalog_changed(row, new_or_deleted=True)]
    changed.extend(row for row in db.dirty if _catalog_changed(row))
    if not changed:
        return
    conn = db.connection()
    dialect = conn.dialect.name
    if dialect not in {"postgresql", "sqlite"}:
        return
    table = StorageWorkSignal.__table__
    # Some standalone SQLite users exercise only the retention or recording
    # metadata models without loading the complete archive/worker schema.
    if dialect == "sqlite" and not inspect(conn).has_table(table.name):
        return
    scopes = set()
    broad = False
    for row in changed:
        scope = _segment_revision_scopes(row) if isinstance(row, RecordingSegment) else None
        if scope is None:
            broad = True
        else:
            scopes.update(scope)

    # The catalog signal is never claimed as a worker lease. The fencing
    # field holds the last scoped writer's global revision. An older writer
    # bumps only revision; until resynchronized, all readers fall back to it.
    # requested_watermark/heartbeat_at name the last broad or unknown write.
    now = datetime.utcnow()
    insert = pg_insert if dialect == "postgresql" else sqlite_insert
    stmt = insert(table).values(
        signal_type=CATALOG_SIGNAL, scope_key=CATALOG_SCOPE, scope={}, status="idle",
        requested_watermark=1, consumed_watermark=0, fencing_token=1, revision=1,
        heartbeat_at=now, created_at=now, updated_at=now,
    )
    unknown = table.c.fencing_token != table.c.revision
    conn.execute(stmt.on_conflict_do_update(
        index_elements=[table.c.signal_type, table.c.scope_key],
        set_={
            "revision": table.c.revision + 1, "fencing_token": table.c.revision + 1,
            "requested_watermark": (table.c.revision + 1 if broad else
                                    case((unknown, table.c.revision + 1), else_=table.c.requested_watermark)),
            "heartbeat_at": now if broad else case((unknown, now), else_=table.c.heartbeat_at),
            "updated_at": now,
        },
    ))
    ordered = sorted(scopes)
    for offset in range(0, len(ordered), 128):
        stmt = insert(table).values([{
            "signal_type": CATALOG_SIGNAL, "scope_key": key, "scope": {}, "status": "idle",
            "requested_watermark": 0, "consumed_watermark": 0, "fencing_token": 0,
            "revision": 1, "created_at": now, "updated_at": now,
        } for key in ordered[offset:offset + 128]])
        conn.execute(stmt.on_conflict_do_update(
            index_elements=[table.c.signal_type, table.c.scope_key],
            set_={"revision": table.c.revision + 1, "updated_at": now},
        ))


def archive_catalog_version(db, scopes=()):
    rows = db.query(
        StorageWorkSignal.scope_key, StorageWorkSignal.revision, StorageWorkSignal.fencing_token,
        StorageWorkSignal.created_at, StorageWorkSignal.updated_at, StorageWorkSignal.heartbeat_at,
        StorageWorkSignal.requested_watermark,
    ).filter(
        StorageWorkSignal.signal_type == CATALOG_SIGNAL,
        StorageWorkSignal.scope_key.in_((CATALOG_SCOPE, *scopes)),
    ).all()
    by_key = {row.scope_key: row for row in rows}
    root = by_key.get(CATALOG_SCOPE)
    if root is None:
        return None
    if not scopes or root.fencing_token != root.revision:
        return ("global", root.revision, root.updated_at)
    marks = [(key, by_key[key].revision, by_key[key].updated_at) for key in scopes if key in by_key]
    return ("scoped-v1", root.created_at, root.requested_watermark, root.heartbeat_at, *marks)


def archive_summary_revision(version, *filters):
    # Include the timestamp as well as the counter, so restored databases
    # branching from an earlier version cannot reuse a later token by count.
    payload = [list(version) if version else None, *filters]
    return hashlib.sha256(json.dumps(payload, default=str, ensure_ascii=False).encode("utf-8")).hexdigest()
