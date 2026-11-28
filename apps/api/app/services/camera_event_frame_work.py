"""Durable, private JPEG work in the existing indexed audit envelope."""
from datetime import timedelta
from uuid import NAMESPACE_OID, UUID, uuid5

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.models.audit_event import AuditEvent


FRAME_WORK_CATEGORY = "camera_event_frame_work"
LEGACY_LINK = "camera_frame.link"
DELETE = "camera_frame.delete"
ARCHIVE = "camera_frame.snapshot_archive"
ARCHIVE_RETRY_SECONDS = 45


def _job(kind, event_id, run_after, metadata=None):
    event_id = str(UUID(str(event_id)))
    return {
        "id": str(uuid5(NAMESPACE_OID, f"km-vms:{kind}:{event_id}")),
        "category": FRAME_WORK_CATEGORY, "event_type": kind, "created_at": run_after,
        "severity": "info", "message_ru": "", "message_en": "",
        "target_type": "camera_event", "target_id": event_id, "metadata": metadata or {},
    }


def _stage(db, jobs):
    if not jobs:
        return
    factory = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    table = AuditEvent.__table__
    # Stable IDs make retries of the originating event transaction idempotent.
    for offset in range(0, len(jobs), 128):
        db.execute(factory(table).values(jobs[offset:offset + 128]).on_conflict_do_nothing(index_elements=["id"]))


def stage_deletions(db, rows, now):
    identifiers = []
    for row in rows:
        data = row.event_metadata or {}
        if not (data.get("ai_snapshot") or data.get("camera_snapshot")):
            continue
        try:
            identifiers.append(_job(DELETE, row.id, now))
        except (TypeError, ValueError):
            # A malformed historical ID cannot name a frame on disk.
            continue
    _stage(db, identifiers)


def stage_archive_frame(db, *, camera_id, event_id, revision, occurred, received, now, segment_minutes):
    # Retry only a failed fast capture, with a deadline covering a normal
    # recording segment's finalization. No schema or always-on scan is needed.
    lifetime = min(60 * 60, max(3 * 60, (segment_minutes or 0) * 60 + 3 * 60))
    expires = received + timedelta(seconds=lifetime)
    if expires > now:
        _stage(db, [_job(ARCHIVE, event_id, now.replace(tzinfo=None), {
            "camera_id": camera_id, "revision": revision, "occurred": occurred.isoformat(),
            "expires": expires.isoformat(),
        })])
