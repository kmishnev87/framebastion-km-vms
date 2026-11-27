from datetime import datetime, timedelta, timezone
import shutil
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from app.models import Camera, RecordingSegment, SystemSettings
from app.models.recording import ArchiveRoot
from app.schemas.ai_recording import PolicyUpdate, RecordingPolicy
from app.services import ai_recording, camera_events
from app.services.onvif_events import Signal
from app.services.recording_schedule import alerts_allowed
from recorder_core.ai_supervisor import AiSupervisor, Frame
from recorder_core.recording_schedule import notification_gate, schedule_decision
from recorder_core.event_recording import ai_policy, event_policy
from test_ai_recording_foundation import active_env, env
from test_ai_event_stage9 import api, offer
from test_event_recording_controller import source_row
from test_self_recovery_stage1374 import worker
from test_stage14_history_large_totals_postgres import history_database


def scheduled(source="camera", *, alerts="schedule", windows=None):
    return {"mode": "scheduled", "source": source, "profile": "none",
            "schedule": {"windows": windows or [{"days": [1], "start": 1320, "end": 420}], "alerts": alerts}}


def stamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


def test_policy_save_exposes_existing_alert_profile_and_old_client_cannot_replace_schedule(active_env):
    client, factory = active_env
    path = "/ai-recording/cameras/1"
    value = client.put(path, json={"expected_revision": 0, "policy": scheduled(), "alert_quiet_minutes": 3})
    assert value.status_code == 200, value.text
    row = value.json()
    assert row["schedule_supported"] and row["recording_enabled"] and row["events_enabled"]
    assert row["policy"]["profile"] == "none" and row["policy"]["prebuffer_seconds"] == 0
    assert row["alert_quiet_minutes"] == 3
    with factory() as db:
        camera = db.get(Camera, 1)
        assert camera.recording_mode == "scheduled"
        assert ai_recording.camera_row(camera, {"event_control": {"status": "schedule_waiting"}})["runtime"]["actual_status"] == "schedule_waiting"
    old = {"expected_revision": row["policy"]["revision"], "policy": {"mode": "continuous", "source": "camera"}}
    failure = client.put(path, json=old)
    assert failure.status_code == 409 and failure.json()["detail"]["code"] == "recording_schedule_upgrade_required"
    assert client.put(path, json={**old, "schedule_capable": True}).status_code == 200
    with factory() as db:
        assert db.get(Camera, 1).recording_mode == "always" and db.get(Camera, 1).enabled


def test_no_source_and_protocol_fallback_do_not_lose_recording_hours(env):
    client, factory = env
    bad = client.put("/ai-recording/cameras/1", json={"expected_revision": 0, "policy": scheduled("none")})
    assert bad.status_code == 422
    good = client.put("/ai-recording/cameras/1", json={"expected_revision": 0, "policy": scheduled("camera")})
    assert good.status_code == 200
    with factory() as db:
        camera = db.get(Camera, 1)
        ai_recording.detach_onvif_recording_source(camera)
        changed = ai_recording.effective_policy(camera)
        assert not camera.enabled and not camera.events_enabled and camera.recording_mode == "scheduled"
        assert changed["source"] == "none"
        assert changed["schedule"] == {"windows": scheduled()["schedule"]["windows"], "alerts": "always"}


@pytest.mark.parametrize("policy", [
    {"mode": "scheduled"},
    {"mode": "events", "source": "camera", "profile": "balanced", **{"schedule": scheduled()["schedule"]}},
    {**scheduled(), "profile": "balanced"},
    scheduled(windows=[{"days": [1], "start": 60, "end": 60}]),
    scheduled(windows=[{"days": [1, 1], "start": 60, "end": 90}]),
    scheduled(windows=[{"days": [0], "start": 60, "end": 90}]),
])
def test_rejects_invalid_or_event_triggered_schedule(policy):
    with pytest.raises(ValidationError):
        RecordingPolicy.model_validate(policy)


@pytest.mark.parametrize("text,open_now", [
    ("2026-11-23T16:59:59", False), ("2026-11-23T17:00:00", True),
    ("2026-11-23T22:00:00", True), ("2026-11-24T01:59:59", True),
    ("2026-11-24T02:00:00", False), ("2026-11-24T17:00:00", False),
])
def test_exact_wall_clock_boundaries_and_alert_parity(active_env, text, open_now):
    _, factory = active_env
    row = source_row(recording_policy={**scheduled(), "schema_version": 1}, analysis_timezone="Asia/Yekaterinburg")
    utc = stamp(text)
    assert (schedule_decision(row, row.recording_policy, utc.timestamp()).request == "continuous") == open_now
    with factory() as db:
        db.get(SystemSettings, 1).timezone = "Asia/Yekaterinburg"
        db.commit()
        assert alerts_allowed(db, row.recording_policy, utc) == open_now
        assert alerts_allowed(db, scheduled(alerts="always"), utc)


@pytest.mark.parametrize("edge", [None, {"days": [1], "start": 60, "end": 60}, {"days": [1], "start": 0, "end": 1440}])
def test_restored_malformed_windows_do_not_open_the_writer(edge):
    policy = {**scheduled("ai", windows=[edge]), "schema_version": 1}
    row = source_row(recording_policy=policy, analysis_timezone="UTC")
    now = stamp("2026-11-23T22:00:00").timestamp()
    assert schedule_decision(row, policy, now).request is None
    assert not notification_gate(row, policy)(now)


def test_ai_outbox_never_uses_activity_from_outside_the_schedule_for_its_quiet_interval(request):
    policy = scheduled("ai", windows=[{"days": [1], "start": 1320, "end": 1380}])
    zone_row = source_row(analysis_timezone="UTC")
    supervisor = AiSupervisor()
    request.addfinalizer(supervisor.stop)
    supervisor.configure({1: ("test", frozenset({"person"}))}, gpu_allowed=False, policy_revisions={1: 2},
                         notification_gates={1: notification_gate(zone_row, policy)})
    supervisor.sources[1].stream = "main"
    start = stamp("2026-11-23T22:00:00").timestamp()

    def accept(offset, detected):
        frame = Frame(1, "test", "main", "h264", b"", b"", time.monotonic(), start+offset)
        return supervisor._accept(frame, {"phase": "sample", "objects": [{"kind": "person"}] if detected else []})

    assert accept(-6, True) is None
    assert accept(-5, True) is None  # Real opening, but cannot seed the outbox.
    assert supervisor.sources[1].activity == start-5  # Analysis itself is still working.
    assert accept(-3, False) is None
    assert accept(1, True) is None
    assert accept(2, True) == (2, [(None, "presence", ("person",))], 60)


def test_scheduled_camera_events_have_no_writer_pulse_and_closed_hours_do_not_create_an_unread_alert(active_env, monkeypatch):
    client, factory = active_env
    path = "/ai-recording/cameras/1"
    assert client.put(path, json={"expected_revision": 0, "policy": scheduled()}).status_code == 200
    lens = {"id": 1, "name": "Fixture"}
    group = {"device_id": "owned-schedule-fixture", "cameras": [lens]}
    def submit(value):
        when = stamp(value).replace(tzinfo=None)
        monkeypatch.setattr(camera_events, "now_utc", lambda: when)
        signal = Signal("motion", "motion", True, False, when, when, False, source={"lens": "1"}, key={"id": "a"})
        with factory() as db:
            return camera_events.record_signal(db, group, lens, signal)
    assert submit("2026-11-23T21:59:59") is None
    assert submit("2026-11-23T22:00:00")
    assert submit("2026-11-24T07:00:00") is None
    with factory() as db:
        assert camera_events.unread_count(db, cached=True) == 1
        state = db.get(Camera, 1).recording_signal_state
        assert "last_activity_at" not in state and "recording_event_opened_at" not in state
    assert client.put(path, json={"expected_revision": 1, "policy": scheduled(alerts="always")}).status_code == 200
    assert submit("2026-11-24T14:00:00")


def test_ai_schedule_admission_uses_same_hours_and_does_not_mark_event_as_recording(api):
    _, factory, _ = api
    with factory() as db:
        camera = db.get(Camera, 7)
        camera.recording_policy = {**camera.recording_policy, **scheduled(
            "ai", windows=[{"days": [4], "start": 840, "end": 852}])}
        db.commit()
    assert not offer(api, second=-710)[1]  # 13:58 local
    identifier, accepted = offer(api)
    assert accepted
    assert not offer(api, second=120)[1]   # 14:12:28 local
    with factory() as db:
        assert camera_events.unread_count(db, cached=True) == 1
        row = camera_events.event_query(db).filter_by(id=identifier).one()
        assert row.event_metadata["ai_notify"] and not row.event_metadata["ai_record"]


def test_recorder_uses_window_even_without_events_and_link_follows_same_state(worker, monkeypatch):
    route = SimpleNamespace(target=object())
    policy = {"schema_version": 1, "revision": 2, **scheduled("ai")}
    row = source_row(recording_policy=policy, recording_mode="scheduled", analysis_timezone="UTC", activity=123, emergency=True)
    dependent = source_row(id=2, recording_policy={"schema_version": 1, "revision": 1, "mode": "linked",
        "source": "none", "profile": "economical", "linked_camera_id": 1})
    assert ai_policy(row) == policy and event_policy(row) is None
    job = worker.get_or_create_job(row)
    monkeypatch.setattr(worker, "retention_ready", lambda *_: True)
    start, idle = Mock(), Mock()
    monkeypatch.setattr(worker, "start_camera", start)
    monkeypatch.setattr(worker, "idle_camera", idle)
    when = stamp("2026-11-23T22:00:00")
    for offset, expect_recording in ((-1, False), (0, True), (9*3600, False)):
        monkeypatch.setattr(worker.time, "time", lambda: (when + timedelta(seconds=offset)).timestamp())
        decisions, links = worker.camera_control_intents([row, dependent], low_disk=False, archive_routes={1: route, 2: route})
        job.event_decision = decisions[1]
        assert bool(job.event_decision.request) == expect_recording
        assert bool(links[2].decision.request) == expect_recording
        worker.sync_camera_writer(row, job, ("mkv", "next_segment", None), False, enabled=True)
    start.assert_called_once_with(row)
    assert [call.args[-1] for call in idle.call_args_list] == ["schedule_waiting", "schedule_waiting"]


def test_postgres_schedule_starts_and_finalizes_a_real_recording_at_its_own_boundaries(
        history_database, worker, tmp_path, monkeypatch):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    from recorder_core.event_buffer import BufferedCamera, capture_command
    from recorder_core.group_recording import GroupWindow
    from recorder_core.storage_activation import recording_start_allowed

    engine = history_database
    monkeypatch.setattr(worker, "engine", engine)
    monkeypatch.setattr(worker, "SessionLocal", sessionmaker(engine))
    monkeypatch.setattr(worker, "shared_recording_window", GroupWindow())
    monkeypatch.setattr(worker, "recording_start_allowed", recording_start_allowed)
    monkeypatch.setattr(worker, "update_camera_status_from_job", lambda job: worker.mark_camera_status(
        job.camera_id, worker.external_camera_status(job.state), job.last_error))
    monkeypatch.setattr(worker, "update_recording_job",
                        lambda job, **fields: worker.recording_job_store().update_recording_job(job, **fields))
    monkeypatch.setattr(worker, "STARTUP_CONFIRM_SECONDS", .3)
    worker.ensure_recording_metadata_schema()
    sample = tmp_path / "source.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=12",
                    "-t", "4", "-c:v", "libx264", "-g", "12", "-preset", "ultrafast", str(sample)],
                   check=True, capture_output=True, timeout=15)

    def capture(url, transport):
        cmd = capture_command(url, transport)
        return cmd[:cmd.index("-rtsp_transport")] + ["-re", "-stream_loop", "-1", "-i", str(sample)] + cmd[cmd.index("-i")+2:]

    monkeypatch.setattr(worker, "BufferedCamera", lambda *args, **hooks: BufferedCamera(*args, command=capture, **hooks))
    monkeypatch.setattr(worker.local_ai, "configure", lambda *_a, **_k: None)
    monkeypatch.setattr(worker.local_ai, "observe", lambda *_: SimpleNamespace(phase="healthy", activity=None, info={"phase":"healthy"}))
    moments = [stamp("2026-11-23T21:59:59").timestamp()]
    monkeypatch.setattr(worker, "schedule_decision", lambda row, policy, _: schedule_decision(row, policy, moments[0]))
    with Session(engine) as db:
        db.add(SystemSettings(id=1, system_initialized=True, timezone="UTC", language="en",
                              storage_path=str(worker.STORAGE_ROOT), recording_format="mkv"))
        db.get(ArchiveRoot, worker.DEFAULT_ARCHIVE_ROOT_ID).physical_identity = "pv1:" + "3"*32
        db.add(Camera(id=1, name="Owned schedule fixture", storage_folder_name="schedule-fixture", protocol="rtsp",
                      host="192.0.2.1", port=554, rtsp_transport="tcp", enabled=True,
                      rtsp_main_url="rtsp://192.0.2.1/fixture", default_record_stream="main", default_live_stream="main",
                      segment_minutes=1))
        db.commit()
        saved = ai_recording.save_policy(db, 1, PolicyUpdate(expected_revision=0, policy=scheduled("ai")), None)
    try:
        worker.sync_cameras()
        assert worker.jobs[1].process is None
        moments[0] += 1
        limit = time.monotonic() + 9
        while time.monotonic() < limit and worker.jobs[1].state != "recording":
            worker.sync_cameras()
            worker.confirm_recording_startups()
            time.sleep(.25)
        assert worker.jobs[1].state == "recording"
        job_id = worker.jobs[1].db_job_id
        moments[0] += 9*3600
        worker.sync_cameras()
        assert worker.jobs[1].process is None
        with Session(engine) as db:
            segments = db.query(RecordingSegment).filter_by(job_id=job_id, status="finalized").all()
            assert segments
            assert camera_events.event_query(db).count() == 0
            assert db.get(Camera, 1).recording_policy["revision"] == saved["policy"]["revision"]
            assert db.get(Camera, 1).enabled  # End of the window is not manual pause.
            for segment in segments:
                subprocess.run(["ffmpeg", "-v", "error", "-i", segment.file_path, "-frames:v", "1", "-f", "null", "-"],
                               timeout=12, check=True, capture_output=True)
    finally:
        for camera_id, job in worker.jobs.items():
            if job.process is not None:
                worker.stop_camera(camera_id, "fixture_end")
            if job.event_buffer is not None:
                job.event_buffer.close()
