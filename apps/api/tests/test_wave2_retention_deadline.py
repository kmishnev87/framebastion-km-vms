from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import ArchiveRoot, Camera, RecordingJob, RecordingSegment, SystemSettings
from app.services import retention_automation as retention
from app.services.system_settings import get_system_settings


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine, tables=[model.__table__ for model in
                            (Camera, ArchiveRoot, RecordingJob, RecordingSegment, SystemSettings)])
    try:
        with Session(engine) as session:
            session.add(SystemSettings(id=1, timezone="UTC"))
            session.commit()
            yield session
    finally:
        engine.dispose()


def add_camera(db, *, name, retention_days):
    camera = Camera(name=name, storage_folder_name=name, host="192.0.2.5", port=554, protocol="rtsp",
                    retention_days=retention_days)
    db.add(camera)
    db.flush()
    return camera


def test_indexed_deadline_follows_live_archive_and_local_calendar(db):
    first = add_camera(db, name="ordinary", retention_days=2)
    second = add_camera(db, name="second", retention_days=7)
    malformed = add_camera(db, name="legacy", retention_days=100000)
    start = datetime(2026, 11, 19, 21, 30)

    def put(camera, name, when, *, status="finalized", ownership="KM VMS"):
        segment = RecordingSegment(camera_id=camera.id, file_path=name, started_at=when,
                                   status=status, ownership=ownership)
        db.add(segment)
        db.commit()
        return segment

    ordinary = put(first, "ordinary", start)
    put(second, "longer", start)
    put(malformed, "invalid", start - timedelta(days=100))
    put(first, "foreign", start - timedelta(days=100), ownership="external")
    put(first, "unfinished", start - timedelta(days=100), status="writing")

    sql = []

    def track(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql.append(statement.lower())

    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", track)
    try:
        assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 22)
    finally:
        event.remove(engine, "before_cursor_execute", track)
    lookups = [s for s in sql if "recording_segments" in s]
    assert len(lookups) == 1 and "limit" in lookups[0] and "group by" not in lookups[0]
    assert sum("system_settings" in s for s in sql) == 1

    settings = get_system_settings(db)
    settings.timezone = "Asia/Yekaterinburg"
    db.commit()
    # 21:30 UTC falls on the next local date. It expires three local
    # midnights later, expressed as a naive UTC instant on the server.
    assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 22, 19)
    imported = put(first, "imported", start - timedelta(days=3))
    assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 19, 19)
    imported.deleted_at = start  # A tombstone is not an eligible minimum.
    db.commit()
    assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 22, 19)
    first.retention_days = 4
    db.commit()
    assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 24, 19)
    db.delete(ordinary)
    db.commit()
    assert retention.earliest_retention_due_at(db) == datetime(2026, 11, 27, 19)


def test_due_signal_uses_absolute_utc_not_worker_local_timezone(db, monkeypatch):
    due = datetime(2026, 11, 25, 19)
    calls = []
    monkeypatch.setattr(retention, "earliest_retention_due_at", lambda _: due)
    monkeypatch.setattr(retention, "publish_work_signal", lambda _db, **kwargs: calls.append(kwargs))
    assert retention.publish_due_retention_signal(db, now=due - timedelta(microseconds=1)) is None
    assert not calls
    retention.publish_due_retention_signal(db, now=due)
    assert calls[0]["watermark"] == 1795633200
