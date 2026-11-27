"""Exercise the real grouped Recorder data path on a temporary PostgreSQL/archive."""
import shutil
import subprocess
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.models import Camera, RecordingSegment, SystemSettings
from app.models.recording import ArchiveRoot
from app.schemas.ai_recording import GroupRecordingUpdate, PolicyUpdate
from app.services import ai_recording, camera_events
from app.services.camera_event_health import Recovery, publish_channel
from app.services.group_recording_settings import save_group_settings
from app.services.onvif_events import Signal
from app.services.schema_migrations import GROUP_RECORDING_MIGRATION
from app.services.storage_operations_foundation import acquire_worker_lease
from recorder_core.event_buffer import BufferedCamera, capture_command
from recorder_core.group_recording import GroupWindow
from recorder_core.storage_activation import recording_start_allowed
from test_self_recovery_stage1374 import worker
from test_stage14_history_large_totals_postgres import history_database


def test_exact_target_admits_real_fresh_schema_and_only_known_legacy_shape(history_database, monkeypatch):
    from app.db.session import Base
    from app.services import bootstrap, schema_update_control
    from app.services.schema_update_types import SchemaControlError

    # history_database has already created the ORM tables; make the dedicated
    # empty test DB exercise the actual first-start initialization instead.
    Base.metadata.drop_all(history_database)
    monkeypatch.setattr(bootstrap, "engine", history_database)
    bootstrap.init_db()
    with Session(history_database) as db:
        schema_update_control.validate_exact_target_noop(db)
        db.execute(text("ALTER TABLE system_settings ADD COLUMN system_name VARCHAR(100) NULL"))
        schema_update_control.validate_exact_target_noop(db)
        db.execute(text("ALTER TABLE system_settings ALTER COLUMN system_name TYPE VARCHAR(101)"))
        with pytest.raises(SchemaControlError, match="no_active_target_shape_fingerprint_mismatch"):
            schema_update_control.validate_exact_target_noop(db)


def test_registered_migration_keeps_existing_settings_default_off(history_database):
    from app.models.schema_version import SchemaVersionState
    from app.services.schema_versioning import CURRENT_BASELINE_ID

    with Session(history_database) as db:
        db.add(SystemSettings(id=1,system_initialized=True,timezone="UTC",language="en",
                              recording_format="mkv",event_recording_emergency_enabled=True))
        db.add(SchemaVersionState(id="current",schema_version=16,baseline_id=CURRENT_BASELINE_ID,
                                  status="current",app_version="1.0.8",app_build_version="1.0.8",source="fixture"))
        db.flush()
        db.execute(text("ALTER TABLE system_settings DROP COLUMN group_recording"))
        migration=GROUP_RECORDING_MIGRATION
        migration.preflight(db)
        assert migration.apply(db)["column_added"]
        assert migration.verify(db)["schema_version"]==17
        enabled,value=db.execute(text("SELECT event_recording_emergency_enabled,group_recording FROM system_settings")).one()
        assert enabled and value is None


def test_a_camera_event_starts_multiple_real_writers_and_ai_extends_the_window(history_database, worker, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("FFmpeg and ffprobe required")
    engine = history_database
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(worker, "shared_recording_window", GroupWindow())
    monkeypatch.setattr(worker, "recording_start_allowed", recording_start_allowed)
    monkeypatch.setattr(worker, "update_camera_status_from_job", lambda job: worker.mark_camera_status(
        job.camera_id, worker.external_camera_status(job.state), job.last_error))
    monkeypatch.setattr(worker, "update_recording_job",
                        lambda job, **fields: worker.recording_job_store().update_recording_job(job, **fields))
    monkeypatch.setattr(worker, "STARTUP_CONFIRM_SECONDS", .4)
    worker.ensure_recording_metadata_schema()
    sample = tmp_path / "camera.mp4"
    subprocess.run(["ffmpeg","-v","error","-f","lavfi","-i","testsrc2=size=320x180:rate=12","-t","8",
                    "-c:v","libx264","-g","12","-preset","ultrafast",str(sample)],
                   timeout=20,check=True,capture_output=True)

    def capture(url, transport):
        cmd = capture_command(url, transport)
        return cmd[:cmd.index("-rtsp_transport")] + ["-re","-stream_loop","-1","-i",str(sample)] + cmd[cmd.index("-i")+2:]

    monkeypatch.setattr(worker, "BufferedCamera", lambda *args, **hooks: BufferedCamera(*args, command=capture, **hooks))
    pulses = {}
    monkeypatch.setattr(worker.local_ai, "configure", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.local_ai, "observe", lambda camera, _: SimpleNamespace(
        phase="healthy", activity=pulses.get(camera), info={"phase":"healthy"}))

    with Session(engine) as db:
        db.add(SystemSettings(id=1, system_initialized=True, timezone="UTC", language="en",
                              storage_path=str(worker.STORAGE_ROOT),recording_format="mkv"))
        db.get(ArchiveRoot,worker.DEFAULT_ARCHIVE_ROOT_ID).physical_identity = "pv1:" + "3"*32
        for cid in (1,2,3):
            db.add(Camera(id=cid,name=f"Fixture {cid}",storage_folder_name=f"owned-{cid}",protocol="onvif",
                          host="192.0.2.1",port=80,rtsp_transport="tcp",enabled=cid!=3,
                          events_enabled=cid==1,rtsp_main_url="rtsp://192.0.2.1/fixture",
                          default_record_stream="main",default_live_stream="main",segment_minutes=1))
        db.commit()
        for cid, source in ((1,"camera"),(2,"ai"),(3,"camera")):
            ai_recording.save_policy(db,cid,PolicyUpdate(expected_revision=0,policy={
                "mode":"events","source":source,"profile":"full_quality",
                "prebuffer_seconds":4,"postrecord_minutes":5,
            }),actor=None)
        save_group_settings(db,GroupRecordingUpdate(expected_revision=0,enabled=True,prebuffer_seconds=2,
                                                    postrecord_minutes=1),None)
        lease=acquire_worker_lease(db,worker_key="group_test_onvif",owner_instance_id="fixture",lease_seconds=150)
    lens={"id":1,"name":"Fixture 1","events_enabled":True}
    group={"device_id":"fixture","recording_generation":"group-current","cameras":[lens]}
    try:
        worker.sync_cameras()
        assert all(job.process is None for job in worker.jobs.values())
        time.sleep(2.3)
        at=datetime.now(timezone.utc).replace(tzinfo=None)
        signal=Signal("RuleEngine/CellMotionDetector/Motion","motion",True,False,at,at,False,
                      source={"VideoSourceConfigurationToken":"fixture"})
        with Session(engine) as db:
            publish_channel(db,group,lease,"group-current","healthy",sample=at,recovery=Recovery())
            db.commit()
        with Session(engine) as db:
            assert camera_events.record_signal(db,group,lens,signal)
        worker.sync_cameras()
        writers = [worker.jobs[cid].process for cid in (1,2)]
        assert all(writers) and worker.jobs[3].process is None
        assert all(worker.jobs[cid].event_decision.request == "group" for cid in (1,2))
        anchor, deadline = worker.shared_recording_window.started_at, worker.shared_recording_window.until
        time.sleep(.2)
        pulses[2] = time.time()
        worker.sync_cameras()
        assert worker.shared_recording_window.started_at == anchor
        assert worker.shared_recording_window.until > deadline
        assert [worker.jobs[cid].process for cid in (1,2)] == writers
        limit=time.monotonic()+10
        while not all(worker.jobs[cid].state=="recording" for cid in (1,2)) and time.monotonic()<limit:
            time.sleep(.25)
            worker.sync_cameras()
            worker.confirm_recording_startups()
        assert all(worker.jobs[cid].state=="recording" for cid in (1,2))
        take = [worker.jobs[cid].db_job_id for cid in (1,2)]
        worker.shared_recording_window.deadline=time.monotonic()-1
        worker.sync_cameras()
        assert all(job.process is None for job in worker.jobs.values())
        with Session(engine) as db:
            found=db.query(RecordingSegment).filter(RecordingSegment.job_id.in_(take)).all()
            assert {segment.camera_id for segment in found if segment.status=="finalized"}=={1,2}
            assert camera_events.event_query(db).count()==1
            assert db.get(Camera,1).recording_policy["postrecord_minutes"]==5
            for segment in found:
                if segment.status == "finalized":
                    subprocess.run(["ffmpeg","-v","error","-i",segment.file_path,"-frames:v","1","-f","null","-"],
                                   timeout=12,check=True,capture_output=True)
    finally:
        for cid, job in worker.jobs.items():
            if job.process is not None:
                worker.stop_camera(cid,"fixture_end")
            if job.event_buffer is not None:
                job.event_buffer.close()
