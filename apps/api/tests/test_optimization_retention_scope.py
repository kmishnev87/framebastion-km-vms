"""Keep a segment's retirement work local without losing durable wakeups."""

import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import ArchiveRoot, Camera, RecordingJob, RecordingSegment, SystemSettings
from app.models.storage_operation import StorageOperation, StorageWorkerLease, StorageWorkSignal
from app.services import retention_automation as retention
from app.services.storage_operations_foundation import canonical_operation_scope, work_signal_scope_key


@pytest.fixture
def archive():
    engine = create_engine("sqlite://")
    models = (Camera, ArchiveRoot, RecordingJob, RecordingSegment, SystemSettings,
              StorageOperation, StorageWorkerLease, StorageWorkSignal)
    Base.metadata.create_all(engine, tables=[model.__table__ for model in models])
    with Session(engine) as db:
        db.add(SystemSettings(id=1, timezone="UTC"))
        cameras = [
            Camera(name=f"camera-{n}", storage_folder_name=f"camera-{n}",
                   host="camera.invalid", port=554, protocol="rtsp", storage_quota_gb=32, retention_days=0)
            for n in range(8)
        ]
        db.add_all(cameras)
        db.flush()
        ids = [camera.id for camera in cameras]
        db.bulk_insert_mappings(RecordingSegment, [
            dict(camera_id=camera_id, file_path=f"{camera_id}/{n}.mkv",
                 started_at=datetime(2026, 11, 1) + timedelta(minutes=n * 5), size_bytes=1024,
                 ownership="KM VMS", source="recorder", status="finalized")
            for camera_id in ids for n in range(36)
        ])
        db.commit()
        yield db, ids
    engine.dispose()


def _camera_generation(db, camera_id, *, should_preempt=lambda: False):
    key, = retention.pending_camera_retention_keys(db)
    assert key == work_signal_scope_key({"camera_ids": [camera_id]})
    handle = retention.claim_retention_signal(db, owner_instance_id="scoped-test", camera_scope_key=key)
    return retention.run_retention_signal_generation(db, handle, page_size=10, should_preempt=should_preempt)


def test_one_changed_camera_does_not_remeasure_other_histories(archive, monkeypatch):
    db, ids = archive
    camera_id = ids[3]
    measurements, queries = [], []
    real_measure = retention.measure_camera_retention

    def measure(db, snapshot):
        measurements.append(snapshot["camera_id"])
        return real_measure(db, snapshot)

    def track(_conn, _cursor, sql, *_rest):
        if "recording_segments" in sql.lower():
            queries.append(sql.lower())

    monkeypatch.setattr(retention, "measure_camera_retention", measure)
    engine = db.get_bind()
    event.listen(engine, "before_cursor_execute", track)
    try:
        retention.ensure_retention_signal(db)
        retention.advance_retention_signal(db)
        full_handle = retention.claim_retention_signal(db, owner_instance_id="full-test")
        full = retention.run_retention_signal_generation(db, full_handle, page_size=10, should_preempt=lambda: False)
        assert full["processed_camera_count"] == 8 and measurements == ids
        full_queries = len(queries)
        measurements.clear()
        queries.clear()

        retention.advance_retention_signal(db, camera_id=camera_id)
        retention.advance_retention_signal(db, camera_id=camera_id)
        assert retention.retention_signal_status(db)["pending"]
        scoped = _camera_generation(db, camera_id)
        assert scoped["claimed_watermark"] == 2
        assert scoped["processed_camera_count"] == 1 and measurements == [camera_id]
        assert len(queries) == 2 < full_queries
        assert all("distinct" not in sql for sql in queries)
        assert not retention.retention_signal_status(db)["pending"]
        assert retention.claim_retention_signal(db, owner_instance_id="unused") is None
    finally:
        event.remove(engine, "before_cursor_execute", track)


def test_scoped_changes_during_claim_and_preemption_stay_scoped(archive, monkeypatch):
    db, ids = archive
    camera_id = ids[0]
    retention.advance_retention_signal(db, camera_id=camera_id)
    seen = []

    def operation(tx, snapshot, **_kwargs):
        seen.append(snapshot)
        retention.advance_retention_signal(tx, camera_id=camera_id)
        return {"status": "compliant"}

    monkeypatch.setattr(retention, "run_camera_retention_operation", operation)
    run = _camera_generation(db, camera_id, should_preempt=lambda: True)
    assert run["status"] == "preempted"
    assert len(seen) == 1
    assert seen[0]["camera_id"] == camera_id
    assert retention._camera_operation_id(camera_id, 1, seen[0]["signal_scope_row_id"]) != retention._camera_operation_id(camera_id, 1)
    row, = db.query(StorageWorkSignal).all()
    # One real change during the claim; no artificial rerun of a completed camera.
    assert row.status == "pending" and row.requested_watermark == 2 and row.consumed_watermark == 1
    assert row.scope["camera_ids"] == [camera_id]


def test_persistent_pressure_drains_other_cameras_instead_of_restarting(archive, monkeypatch):
    db, ids = archive
    seen = []
    def operation(tx, snapshot, **kwargs):
        seen.append(snapshot["camera_id"])
        return {"status": "compliant"}
    monkeypatch.setattr(retention, "run_camera_retention_operation", operation)
    retention.advance_retention_signal(db)
    handle = retention.claim_retention_signal(db, owner_instance_id="pressure-test")
    for _ in ids:
        retention.run_retention_signal_generation(db, handle, page_size=10, should_preempt=lambda: True)
        keys = retention.pending_camera_retention_keys(db)
        if not keys:
            break
        handle = retention.claim_retention_signal(db, owner_instance_id="pressure-test", camera_scope_key=keys[0])
    assert sorted(seen) == ids
    assert not retention.pending_camera_retention_keys(db)


def test_daily_history_does_not_slow_storage_pressure_checks(monkeypatch):
    from app.services import automatic_retention as task
    from unittest.mock import Mock
    calls = []
    def run(**options):
        calls.append(options["history_due"])
        return {"history_cleanup": {"status": "completed" if options["history_due"] else "not_due"}}
    stop = Mock()
    stop.is_set.return_value = False
    stop.wait.side_effect = [False, False, False, True]
    clock = iter([0, 0, 0, 0, 30, 60, 86401, 86401, 86401])
    monkeypatch.setattr(task, "time", Mock(monotonic=lambda: next(clock)))
    monkeypatch.setattr(task, "_stop_event", stop)
    monkeypatch.setattr(task, "run_automatic_retention_cycle", run)
    task._worker()
    assert calls == [True, False, False, True]


def test_mount_map_reused_only_until_final_mutation(monkeypatch):
    from app.services import recording_storage as storage
    from types import SimpleNamespace
    paths = iter(["/first", "/changed", "/next"])
    monkeypatch.setattr(storage, "_archive_roots_runtime_entries",
        lambda: {"root": {"backend_runtime_path": next(paths)}})
    mount = lambda: str(storage.archive_root_runtime_mount_path(SimpleNamespace(id="root")))
    with storage.mount_map_scope():
        assert [mount() for _ in range(7)] == ["/first"] * 7
        with storage.mount_map_scope():
            assert [mount() for _ in range(7)] == ["/changed"] * 7
    assert mount() == "/next"


def test_initialization_does_not_write_unchanged_global_signal(archive):
    db, _ = archive
    retention.ensure_retention_signal(db)
    first = retention._global_retention_signal(db)
    version = first.revision
    retention.ensure_retention_signal(db)
    db.refresh(first)
    assert first.revision == version and first.status == "idle"


def test_recorder_and_api_use_identical_camera_scope():
    from recorder_core.contracts import CAMERA_RETENTION_SIGNAL_TYPE, camera_retention_signal

    key, encoded = camera_retention_signal(15001)
    assert CAMERA_RETENTION_SIGNAL_TYPE == retention.CAMERA_RETENTION_SIGNAL_TYPE
    assert key == work_signal_scope_key({"camera_ids": [15001]})
    assert json.loads(encoded) == canonical_operation_scope({"camera_ids": [15001]})
