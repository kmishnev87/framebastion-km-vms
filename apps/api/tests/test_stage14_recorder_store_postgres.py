"""Execute Recorder SQL against owned PostgreSQL, not a permissive fake connection."""
import os
from datetime import datetime, timedelta, timezone
import subprocess
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.models.camera import Camera
from app.models.audit_event import AuditEvent
from app.models.recording import ArchiveRoot, RecordingJob, RecordingSegment
from app.models.user import User
from app.services import camera_events, event_workspace_playback
from recorder_core.contracts import UNSET
from recorder_core.job_store import RecordingJobStore
from recorder_core.segment_accounting import SegmentAccounting
from recorder_core.storage_activation import recording_start_allowed
from app.models.storage_operation import StorageOperation
from test_stage14_history_large_totals_postgres import history_database

pytestmark = pytest.mark.skipif(
    not os.getenv('KMVMS_STAGE2_POSTGRES_URL'), reason='owned isolated PostgreSQL required'
)


def test_real_postgres_storage_admission_json_and_partial_recovery(history_database):
    with Session(history_database) as db:
        operation = StorageOperation(id='root-admission', operation_type='archive_root_activation',
            actor_kind='system', actor_key='system:root-admission', system_owner='root-admission',
            idempotency_key='root-admission', request_fingerprint='a' * 64,
            status='queued', scope={}, progress={})
        db.add(operation)
        db.commit()
        assert recording_start_allowed(history_database) is False
        operation.status = 'partial'
        operation.progress = {'activation_writer_fenced': True}
        db.commit()
        assert recording_start_allowed(history_database) is False
        operation.progress = {'activation_writer_fenced': False}
        db.commit()
        assert recording_start_allowed(history_database) is True


def recording_context(engine, tmp_path):
    camera = Camera(name='Recorder SQL proof', storage_folder_name='recorder-sql-proof',
                    protocol='rtsp', host='example.invalid', port=554, enabled=False)
    with Session(engine) as db:
        db.add(camera)
        db.add(ArchiveRoot(id='recorder-sql-root', label='Own test root', root_path=str(tmp_path),
                           physical_identity='pv1:' + '1' * 32, is_active=True))
        db.commit()
        db.refresh(camera)
        camera_id = camera.id
    row = SimpleNamespace(id=camera_id)
    job = SimpleNamespace(camera_id=camera_id, camera_name='Recorder SQL proof',
                          folder_name='recorder-sql-proof', db_job_id=None, pending_db_job_id=None,
                          source_stream=None, archive_root_id='recorder-sql-root',
                          archive_root_path=tmp_path, segment_baseline_paths=set(),
                          known_segment_paths=set(), last_media_progress_at=None,
                          stable_progress_since=None, current_media_size=0,
                          current_media_relative_path=None)
    store = RecordingJobStore(engine, 'recorder-sql-instance', lambda _: 'main',
                              lambda _: 'fingerprint-proof', str, str, lambda *a, **kw: None)
    return row, job, store


def test_real_postgres_job_create_update_clear_and_idempotent_retry(history_database, tmp_path):
    row, job, store = recording_context(history_database, tmp_path)
    identity = store.create_recording_job(row, job)
    assert store.create_recording_job(row, job) == identity
    assert job.pending_db_job_id is None
    with history_database.connect() as connection:
        saved = connection.execute(text('SELECT * FROM recording_jobs')).mappings().one()
        assert saved['id'] == identity
        assert saved['input_fingerprint'] == 'fingerprint-proof'
        assert saved['recorder_instance_id'] == 'recorder-sql-instance'
        assert saved['state'] == 'starting'
    store.update_recording_job(job, state='error', last_error='controlled failure',
                               last_error_type='probe', last_exit_code=3, ffmpeg_pid=123)
    store.clear_recording_job_error(job)
    store.update_recording_job(job, state='stopped', stop_reason='disabled', stopped=True,
                               last_error=UNSET)
    with history_database.connect() as connection:
        saved = connection.execute(text('SELECT * FROM recording_jobs')).mappings().one()
        assert saved['state'] == 'stopped' and saved['stop_reason'] == 'disabled'
        assert saved['stopped_at'] is not None
        assert saved['last_error'] is None and saved['last_error_type'] is None
        assert saved['last_exit_code'] is None and saved['ffmpeg_pid'] == 123


@pytest.mark.parametrize("source", ["camera", "ai"])
def test_utc_recorder_trigger_receipt_reaches_event_playback(history_database, tmp_path, monkeypatch, source):
    # A real Recorder transaction and SQL trigger receipt, not a manually
    # injected audit name. All database sessions use a non-UTC zone.
    event.listen(history_database, "begin",
                 lambda conn: conn.exec_driver_sql("SET LOCAL TIME ZONE 'Asia/Yekaterinburg'"))
    row, job, store = recording_context(history_database, tmp_path)
    store.create_recording_job(row, job)
    path = tmp_path / "late.mkv"
    path.write_bytes(b"late file")
    from app.routers import chronology, camera_events as camera_routes
    monkeypatch.setattr(chronology, "_resolve_segment_path", lambda _: path)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db.session import get_db
    from app.routers.deps import get_current_user

    with Session(history_database) as db:
        at = db.execute(text("SELECT timezone('UTC', NOW())")).scalar_one() - timedelta(seconds=3)
        db.get(Camera, row.id).enabled = True
        db.add(User(id=1, username="fixture", password_hash="fixture-only", role="admin", is_active=True))
        identifier = str(uuid.uuid4())
        db.add(AuditEvent(
            id=identifier, category=camera_events.CATEGORY, event_type="camera.motion",
            severity="info", message_ru="", message_en="", target_type="camera", target_id=str(row.id),
            target_name=job.camera_name, created_at=at,
            event_metadata={"occurred_at": at.replace(tzinfo=timezone.utc).isoformat(),
                            **({"origin": "nas_ai"} if source == "ai" else {})},
        ))
        db.commit()
    trigger = at.replace(tzinfo=timezone.utc).timestamp(), source
    store.update_recording_job(job, state="starting", ffmpeg_pid=123, started_trigger=trigger)
    store.update_recording_job(job, state="starting", ffmpeg_pid=123, started_trigger=trigger)
    with Session(history_database) as db:
        receipt, = db.query(AuditEvent).filter(AuditEvent.category == "recorder").all()
        assert abs((receipt.created_at - at).total_seconds() - 3) < 2
        seg = RecordingSegment(job_id=job.db_job_id, camera_id=row.id, file_path=str(path), relative_path=path.name,
                               archive_root_id=job.archive_root_id, archive_root_resolution_status="resolved",
                               status="finalized", started_at=at+timedelta(seconds=3),
                               ended_at=at+timedelta(seconds=20), finalized_at=at+timedelta(seconds=20),
                               duration_sec=17, size_bytes=path.stat().st_size)
        db.add(seg)
        db.flush()
        segment_id = seg.id
        db.commit()
        evidence = camera_events.serialize(db.get(AuditEvent, identifier))
        assert event_workspace_playback._event_trigger_jobs(db, row.id, evidence, at)[0] == {job.db_job_id}
    app = FastAPI()
    app.include_router(camera_routes.router)
    def test_db():
        with Session(history_database) as db:
            yield db
    def actor():
        with Session(history_database) as db:
            return db.get(User, 1)
    app.dependency_overrides.update({get_db: test_db, get_current_user: actor})
    with TestClient(app) as client:
        base = f"/camera-events/{identifier}"
        evidence = client.get(base+"/evidence").json()["archive"]
        assert evidence["state"] == "ready"
        result = client.get(base+"/workspace-target", params={"mode": "recordings"}).json()
        assert result["segments"][0]["segment_id"] == segment_id
        assert datetime.fromisoformat(result["timestamp_utc"]) == datetime.fromisoformat(evidence["timestamp_utc"])


def test_real_postgres_segments_receipts_progress_and_retention_signal(history_database, tmp_path):
    row, job, store = recording_context(history_database, tmp_path)
    store.create_recording_job(row, job)
    processed = []
    accounting = SegmentAccounting(
        engine=history_database, default_record_stream='main', media_stall_seconds=60,
        storage_relative_path=lambda path, *, root: path.relative_to(root).as_posix(),
        parse_segment_start_time=lambda _: datetime.utcnow() - timedelta(seconds=2),
        path_format_metadata=lambda _: {'container_format': 'mkv', 'file_extension': '.mkv',
                                       'mime_type': 'video/x-matroska'},
        remember_processed_segment=lambda *args: processed.append(args),
        redact_text=str, truncate_error=str, classify_error=lambda _: 'controlled',
        log_event=lambda *a, **kw: None, write_audit_event=lambda **kw: None,
    )
    path = tmp_path / 'recording.mkv'
    def write_media(seconds):
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc=size=160x90:rate=5', '-t', str(seconds),
                        '-c:v', 'mpeg4', '-threads', '1', '-an', '-y', str(path)],
                       check=True, capture_output=True, timeout=15)
    write_media(1)
    accounting.create_segment_metadata_if_needed(job, path)
    accounting.create_segment_metadata_if_needed(job, path)
    assert job.known_segment_paths == {'recording.mkv'}
    write_media(2)
    assert accounting.update_writing_segment_progress(job, path)
    with history_database.connect() as connection:
        assert connection.execute(text(
            "SELECT revision FROM storage_work_signals WHERE signal_type = 'recordings_catalog_revision'"
        )).scalar_one_or_none() is None
    assert accounting.finalize_segment_path(job, path)
    assert not accounting.finalize_segment_path(job, path)
    with history_database.connect() as connection:
        segment = connection.execute(text('SELECT * FROM recording_segments')).mappings().one()
        receipt = connection.execute(text('SELECT * FROM recorder_file_receipts')).mappings().one()
        signal = connection.execute(text(
            "SELECT * FROM storage_work_signals WHERE signal_type = 'retention_camera_evaluate'"
        )).mappings().one()
        catalog = connection.execute(text(
            "SELECT * FROM storage_work_signals WHERE signal_type = 'recordings_catalog_revision' AND scope_key = 'catalog'"
        )).mappings().one()
        assert catalog["status"] == "idle" and catalog["revision"] == 1
        assert catalog["revision"] == catalog["fencing_token"] == catalog["requested_watermark"]
        versions = dict(connection.execute(text(
            "SELECT scope_key, revision FROM storage_work_signals "
            "WHERE signal_type = 'recordings_catalog_revision' AND scope_key != 'catalog'"
        )).all())
        camera, day = segment["camera_id"], segment["started_at"].date().toordinal()
        assert versions == {f"camera:{camera % 4096}": 1, f"day:{day % 4096}": 1,
                            f"camera-day:{(camera * 1019 + day) % 65536}": 1}
        assert segment['status'] == receipt['state'] == 'finalized'
        assert segment['size_bytes'] == receipt['size_bytes'] == path.stat().st_size
        assert receipt['segment_id'] == signal['requested_watermark'] == segment['id']
        assert signal["scope"]["camera_ids"] == [camera]
        assert not signal["scope"]["global"]
        from app.services.storage_operations_foundation import work_signal_scope_key
        assert signal["scope_key"] == work_signal_scope_key({"camera_ids": [camera]})
        assert connection.execute(text(
            "SELECT COUNT(*) FROM storage_work_signals WHERE signal_type = 'retention_evaluate'"
        )).scalar_one() == 0
    failed = tmp_path / 'failed.mkv'
    failed.write_bytes(b'partial owned bytes')
    accounting.create_segment_metadata_if_needed(job, failed)
    accounting.mark_segment_failed(job, 'failed.mkv', 'controlled partial file')
    with history_database.connect() as connection:
        assert connection.execute(text("SELECT status FROM recording_segments WHERE relative_path='failed.mkv'")).scalar_one() == 'failed'


def test_real_postgres_failed_job_commit_does_not_publish_authority(history_database, tmp_path):
    row, job, store = recording_context(history_database, tmp_path)

    def reject_commit(connection):
        raise ConnectionError('controlled commit failure')

    event.listen(history_database, 'commit', reject_commit)
    try:
        with pytest.raises(ConnectionError, match='controlled commit failure'):
            store.create_recording_job(row, job)
    finally:
        event.remove(history_database, 'commit', reject_commit)
    pending = job.pending_db_job_id
    assert pending and job.db_job_id is None
    with history_database.connect() as connection:
        assert connection.execute(text('SELECT count(*) FROM recording_jobs')).scalar_one() == 0
    assert store.create_recording_job(row, job) == pending
    with history_database.connect() as connection:
        assert connection.execute(text('SELECT count(*) FROM recording_jobs')).scalar_one() == 1


def test_writing_progress_batch_commits_once_and_isolates_a_failed_camera(history_database, tmp_path):
    engine = history_database
    pending = []
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with Session(engine) as db:
        db.add(ArchiveRoot(id="batch", label="Batch fixture", root_path=str(tmp_path)))
        for number in range(16):
            directory = f"fixture-{number}"
            cid, job_id = 100 + number, f"job-{number}"
            db.add(Camera(id=cid, name=directory, storage_folder_name=directory, host="camera.invalid",
                          port=554, protocol="rtsp"))
            db.add(RecordingJob(id=job_id, camera_id=cid, state="recording", started_at=now))
            path = tmp_path / (directory + ".mkv")
            path.write_bytes(b"x" * (256 + number))
            db.add(RecordingSegment(camera_id=cid, archive_root_id="batch", job_id=job_id, started_at=now,
                file_path=str(path), relative_path=path.name, size_bytes=5, ownership="KM VMS", source="recorder",
                status="finalized" if number == 15 else "writing"))
            pending.append((SimpleNamespace(camera_id=cid, db_job_id=job_id, archive_root_id="batch",
                archive_root_path=tmp_path, known_segment_paths={path.name}, last_media_progress_at=None,
                stable_progress_since=None, current_media_size=0, current_media_relative_path=None), path))
        db.commit()
    accounting = SegmentAccounting(
        engine=engine, default_record_stream="main", media_stall_seconds=60,
        storage_relative_path=lambda path, *, root: path.relative_to(root).as_posix(),
        parse_segment_start_time=lambda _: now, path_format_metadata=lambda _: {},
        remember_processed_segment=lambda *_: None, redact_text=str, truncate_error=str,
        classify_error=str, log_event=lambda *a, **kw: None, write_audit_event=lambda **kw: None,
    )
    transactions = []
    def began(_conn):
        transactions.append(True)

    event.listen(engine, "begin", began)
    try:
        assert len(accounting.batch_writing_progress(pending)) == 16
        assert len(transactions) == 1
        assert all(job.current_media_size == path.stat().st_size for job, path in pending[:-1])
        assert pending[-1][0].last_media_progress_at is None
        timestamp = pending[1][0].last_media_progress_at
        accounting.batch_writing_progress(pending)
        assert pending[1][0].last_media_progress_at == timestamp
    finally:
        event.remove(engine, "begin", began)

    for _, path in pending:
        path.write_bytes(path.read_bytes() + b"new")
    def fail_selected(_conn, _cursor, sql, params, *_rest):
        if "UPDATE recording_segments AS target" in sql and "job-0" in params["jobs"]:
            raise RuntimeError("fixture rejected this camera's progress")

    event.listen(engine, "before_cursor_execute", fail_selected)
    try:
        assert len(accounting.batch_writing_progress(pending)) == 15
    finally:
        event.remove(engine, "before_cursor_execute", fail_selected)
    assert pending[0][0].current_media_size == 256
    assert pending[1][0].current_media_size == 260
    with Session(engine) as db:
        assert db.query(RecordingSegment).filter_by(job_id="job-15").one().size_bytes == 5
