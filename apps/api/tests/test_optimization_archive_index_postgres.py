from datetime import datetime, timedelta


from app.db.session import Base
from app.models.camera import Camera
from app.models.recording import RECORDING_INTERVAL_INDEX, RecordingSegment
from app.routers.chronology import _finalized_segments_query, _segment_overlap_sql
from app.services.archive_timing import indexed_segment_overlap
from app.services.schema_migrations import ARCHIVE_INTERVAL_INDEX_MIGRATION, execute_migration_plan
from test_schema_migration_runner_stage3 import seed_state
from test_schema_migration_runner_stage3_postgres import pg_session


def test_index_upgrade_keeps_exact_ranges_and_point_boundaries(pg_session):
    engine, db = pg_session
    Base.metadata.create_all(engine)
    RECORDING_INTERVAL_INDEX.drop(engine)
    seed_state(db, version=17)
    start = datetime(2026, 11, 1, 23, 59, 57, 912345)
    first = Camera(name="camera", storage_folder_name="camera", host="camera.invalid", port=554, protocol="rtsp")
    db.add(first)
    db.flush()
    camera_id = first.id

    def add(offset, *, duration=0, end=None, **fields):
        start_at = start + timedelta(seconds=offset)
        row = RecordingSegment(
            camera_id=camera_id, file_path=str(offset), relative_path=str(offset),
            ownership="KM VMS", source="recorder", status=fields.pop("status", "finalized"),
            started_at=start_at, ended_at=None if end is None else start + timedelta(seconds=end),
            duration_sec=duration, **fields,
        )
        db.add(row)
        db.flush()
        return row.id

    long_running = add(-12 * 60 * 60, end=0.5)
    previous = add(-10, end=0)
    duration_only = add(0, duration=10)
    fallback = add(10, duration=4, end=8)
    empty = add(0.3)
    writing = add(0.3, duration=5, status="writing")
    tombstone = add(0.3, duration=5, deleted_at=start)
    db.commit()
    outcome = execute_migration_plan(db, target_version=18)
    assert outcome["executed_migrations"] == [ARCHIVE_INTERVAL_INDEX_MIGRATION.migration_id]
    assert ARCHIVE_INTERVAL_INDEX_MIGRATION.verify(db)["archive_interval_index"] == "gist"
    assert execute_migration_plan(db, target_version=18)["executed_migrations"] == []

    def result(condition):
        return {row.id for row in _finalized_segments_query(db).filter(
            RecordingSegment.camera_id == camera_id, condition,
        ).with_entities(RecordingSegment.id)}

    assert result(_segment_overlap_sql(db, start, start, point=True)) == {long_running, duration_only}
    assert result(_segment_overlap_sql(db, start, start + timedelta(seconds=10))) == {long_running, duration_only}
    boundary = start + timedelta(seconds=10)
    assert result(_segment_overlap_sql(db, boundary, boundary, point=True)) == {fallback}
    assert result(indexed_segment_overlap(db, boundary, boundary + timedelta(seconds=4))) == {fallback}
    assert result(indexed_segment_overlap(db, boundary, boundary)) == set()
    assert db.query(RecordingSegment).count() == 7
    assert len({long_running, previous, duration_only, fallback, empty, writing, tombstone}) == 7
