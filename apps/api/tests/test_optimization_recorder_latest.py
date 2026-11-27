from datetime import datetime, timedelta

from sqlalchemy import event, text

from app.db.session import Base
from app.models import Camera, RecordingSegment, SystemSettings
from app.services import recorder_diagnostics, recorder_runtime_status
from test_schema_migration_runner_stage3_postgres import pg_session


def test_card_status_skips_archive_and_diagnostic_uses_exact_index(pg_session, monkeypatch):
    engine, db = pg_session
    Base.metadata.create_all(engine)
    db.add(SystemSettings(id=1, timezone="UTC"))
    db.add(Camera(id=1, name="Fixture", storage_folder_name="fixture", host="camera.invalid", port=554, protocol="rtsp"))
    db.commit()

    base = datetime(2026, 11, 1)
    db.bulk_insert_mappings(RecordingSegment, [
        dict(camera_id=1, file_path=f"{i}.mkv", status="finalized", source="recorder",
             started_at=base+timedelta(minutes=i*5), finalized_at=base+timedelta(minutes=(i+1)*5))
        for i in range(16000)
    ])
    near = base + timedelta(days=70)
    latest = RecordingSegment(camera_id=1, file_path="selected.mkv", status="ready", source="recorder",
                              started_at=near, ended_at=near+timedelta(seconds=10), finalized_at=near+timedelta(seconds=12))
    unconfirmed = RecordingSegment(camera_id=1, file_path="unconfirmed.mkv", status="finalized", source="recorder",
                                   started_at=near+timedelta(minutes=20), finalized_at=None)
    deleted = RecordingSegment(camera_id=1, file_path="tombstone.mkv", status="deleted", source="recorder",
                               started_at=near+timedelta(minutes=20), finalized_at=near+timedelta(minutes=30))
    db.add_all([latest, unconfirmed, deleted])
    db.commit()
    db.execute(text("ANALYZE recording_segments"))

    real = recorder_runtime_status.latest_archive_segments
    calls = []
    def trace(*args, **kwargs):
        calls.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(recorder_runtime_status, "latest_archive_segments", trace)
    card = recorder_diagnostics.build_recorder_summary(db, include_finalized_history=False)
    detail = recorder_diagnostics.build_recorder_summary(db)
    assert len(calls) == 1
    minimal, full = card["camera_recording_states"][0], detail["camera_recording_states"][0]
    for key in ("confirmed_recording", "current_failure", "job_state", "heartbeat_current"):
        assert minimal[key] == full[key]
    assert minimal["latest_finalized_segment_time"] is None
    assert full["latest_finalized_segment_time"] == latest.finalized_at.isoformat() + "Z"

    statements = []
    def capture(_conn, _cursor, sql, params, *_rest):
        if "JOIN recording_segments ON recording_segments.id = (SELECT" in sql:
            statements.append((sql, params))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert real(db)[1].id == latest.id
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    sql, params = statements[0]
    plan = db.connection().exec_driver_sql("EXPLAIN (FORMAT JSON) " + sql, params).scalar_one()
    assert "ix_recording_segments_camera_latest" in str(plan)
