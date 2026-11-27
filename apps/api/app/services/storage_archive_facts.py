"""One versioned metadata projection shared by storage and retention status."""
from __future__ import annotations

from collections import defaultdict
from threading import Lock
from time import monotonic
from weakref import WeakKeyDictionary

from sqlalchemy import and_, func, or_
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.models.recording import RecordingSegment
from app.models.recordings_catalog import archive_catalog_version


COUNTABLE_ARCHIVE_SEGMENT_STATUSES = {"finalized", "ready"}
METADATA_PROBLEM_STATUSES = {
    "missing_file", "orphan_metadata", "zero_size_file", "partial_file",
    "corrupted_file", "stale_writing_segment", "invalid_path", "path_outside_storage",
    "unreadable_file", "storage_unavailable", "root_unresolved", "skipped",
}
_PROBLEMS = tuple(sorted(METADATA_PROBLEM_STATUSES))
_lock = Lock()
_cache = WeakKeyDictionary()
_recheck_after_seconds = 120


def _collect(db: Session) -> tuple:
    segments = RecordingSegment
    live = segments.deleted_at.is_(None)
    owned = and_(segments.ownership == "KM VMS", segments.source == "recorder")
    countable = and_(live, owned, segments.status.in_(tuple(sorted(COUNTABLE_ARCHIVE_SEGMENT_STATUSES))))
    final = and_(live, owned, segments.status == "finalized")
    positive = segments.size_bytes > 0
    unknown = or_(segments.size_bytes.is_(None), segments.size_bytes <= 0)
    by_problem = [
        func.count(segments.id).filter(countable, segments.reconciliation_status == key).label(key)
        for key in _PROBLEMS
    ]
    return tuple(db.query(
        segments.archive_root_id.label("root_id"), segments.camera_id,
        func.count(segments.id).filter(countable).label("segment_count"),
        func.coalesce(func.sum(segments.size_bytes).filter(countable), 0).label("used_bytes"),
        func.min(segments.started_at).filter(countable).label("oldest"),
        func.max(segments.started_at).filter(countable).label("newest"),
        func.max(segments.reconciliation_checked_at).filter(countable).label("checked_at"),
        func.max(segments.camera_name_snapshot).filter(countable).label("camera_snapshot"),
        func.count(segments.id).filter(segments.deleted_at.isnot(None)).label("deleted_rows"),
        func.count(segments.id).filter(live, ~owned).label("foreign_rows"),
        func.count(segments.id).filter(final).label("retained_count"),
        func.coalesce(func.sum(segments.size_bytes).filter(final, positive), 0).label("retained_bytes"),
        func.count(segments.id).filter(final, unknown).label("retained_unknown"),
        func.min(segments.started_at).filter(final).label("retained_oldest"),
        *by_problem,
    ).group_by(segments.archive_root_id, segments.camera_id).all())


def archive_metadata_facts(db: Session) -> tuple:
    bind = db.get_bind()
    if db.new or db.dirty or db.deleted:
        return _collect(db)
    if bind.dialect.name != "postgresql":
        # SQLite fixtures and legacy imports can write rows without catalog
        # hooks. Keep one shared fresh projection for each such request.
        return _collect(db)
    engine = bind.engine if isinstance(bind, Connection) else bind
    with _lock:
        version = archive_catalog_version(db)
        hit = _cache.get(engine)
        now = monotonic()
        if version is not None and hit and hit[0] == version and now - hit[1] < _recheck_after_seconds:
            return hit[2]
        rows = _collect(db)
        # A call spanning a concurrent commit must not publish the new totals
        # under the older catalog generation. Never reuse unknown generations.
        if version is not None and archive_catalog_version(db) == version:
            _cache[engine] = (version, now, rows)
        return rows


def archive_problem_rows(rows):
    for row in rows:
        for key in _PROBLEMS:
            if count := row._mapping[key]:
                yield row.root_id, row.camera_id, key, count


def retention_by_camera(rows) -> dict:
    result = defaultdict(lambda: [0, 0, 0, None])
    for row in rows:
        if not row.retained_count:
            continue
        values = result[row.camera_id]
        values[0] += int(row.retained_count)
        values[1] += int(row.retained_bytes)
        values[2] += int(row.retained_unknown)
        if row.retained_oldest is not None and (values[3] is None or row.retained_oldest < values[3]):
            values[3] = row.retained_oldest
    return result
