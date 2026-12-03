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
FAST_CAPTURE_SECONDS = 4
FIRST_PUSH_SECONDS = 2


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
        return False
    factory = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    table = AuditEvent.__table__
    # Stable IDs make retries of the originating event transaction idempotent.
    for offset in range(0, len(jobs), 128):
        db.execute(factory(table).values(jobs[offset:offset + 128]).on_conflict_do_nothing(index_elements=["id"]))
    return True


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
    return _stage(db, identifiers)


def archive_frame_id(event_id):
    return str(uuid5(NAMESPACE_OID, f"km-vms:{ARCHIVE}:{UUID(str(event_id))}"))


def expects_archive(db, camera, occurred):
    from app.services.recording_schedule import recording_window_open

    policy = camera.recording_policy or {}
    return bool(camera.enabled and (policy.get("mode") != "scheduled" or recording_window_open(db, policy, occurred)))


def stage_archive_frame(db, *, camera_id, event_id, revision, occurred, received, segment_minutes, ai=False):
    # Durable even if the bounded fast queue is full. Let the fast path finish
    # first, and keep enough time for a normal recording segment to finalize.
    lifetime = min(60 * 60, max(3 * 60, (segment_minutes or 0) * 60 + 3 * 60))
    expires = received + timedelta(seconds=lifetime)
    run_after = received + timedelta(seconds=FAST_CAPTURE_SECONDS)
    return _stage(db, [_job(ARCHIVE, event_id, run_after.replace(tzinfo=None), {
        "camera_id": camera_id, "revision": revision, "occurred": occurred.isoformat(timespec="microseconds"),
        "received": received.isoformat(timespec="microseconds"), "ai": ai,
        "expires": expires.isoformat(),
    })])


def notify_committed_frames():
    """Wake the local subscriber after the transaction publishing work commits."""
    from app.services.ai_event_history import wake_frame_jobs

    wake_frame_jobs()
