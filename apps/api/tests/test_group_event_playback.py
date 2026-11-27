"""Every qualifying group event must open its own real Recorder job."""
import json
import os
from datetime import timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import ArchiveRoot, RecordingJob, RecordingSegment
from app.models.user import User
from app.routers import chronology
from app.services.camera_events import AI_ORIGIN, CATEGORY
from recorder_core.group_recording import GroupSettings, GroupWindow, source_activity, source_triggers
from recorder_core.job_store import RecordingJobStore
from test_camera_events_api_stage172 import api
from test_stage14_history_large_totals_postgres import history_database


def test_group_archive_uses_each_cameras_exact_event_and_its_own_job(api, monkeypatch, tmp_path):
    client, factory, fixture_event, app = api
    app.include_router(chronology.router)
    monkeypatch.setattr(chronology, "_resolve_segment_path", lambda row: tmp_path / row.relative_path)
    expected = {}
    with factory() as db:
        at = db.get(AuditEvent, fixture_event).created_at
        epoch = at.replace(tzinfo=timezone.utc).timestamp()
        start, now = epoch + 1, epoch + 2.25
        window = GroupWindow()
        settings = GroupSettings(1, 0, 60, epoch - 5)
        root = ArchiveRoot(id=str(uuid4()), label="Fixture", root_path=str(tmp_path))
        db.add(root)
        for camera in (2, 3):
            db.add(Camera(id=camera, name=f"Camera {camera}", storage_folder_name=f"camera{camera}",
                          host=f"192.0.2.{camera}", port=554, protocol="onvif", enabled=True))

        def camera_row(cid, latest):
            return SimpleNamespace(id=cid, enabled=True, protocol="onvif", events_enabled=True,
                event_receiver_current=True, recording_policy={"revision": 1}, recording_signal_state={
                    "source": "camera", "policy_revision": 1, "source_generation": "gen",
                    "source_confirmed": True, "channel": {"generation": "gen", "policy_revision": 1},
                    "recording_event_opened_at": epoch,
                    "last_activity_at": (at + timedelta(seconds=latest)).isoformat() + "Z"})

        # Independent exact ONVIF openings share the same timestamp. Camera
        # 2 already received newer presence progress before the first poll.
        cameras = [camera_row(1, 0), camera_row(2, .75),
                   SimpleNamespace(id=3, enabled=True, recording_signal_state={})]
        triggers = []
        pulses = []
        for row in cameras[:2]:
            pulse = source_activity(row, None, start)
            pulses.append(pulse)
            triggers.extend(source_triggers(row, None, start, pulse))
        window.reconcile(settings, [*pulses, *(entry[0] for entry in triggers)], now=start, clock=100,
                         boot=epoch - 5, camera_triggers=triggers)
        episode = window.episode_key
        assert window.started_at == epoch
        assert window.triggers_for(1) == ((epoch, "camera"),)
        assert window.triggers_for(2) == ((epoch, "camera"),)
        assert window.triggers_for(3) == ()

        def make_job(cid, label, first_frame):
            job_id = str(uuid4())
            db.add(RecordingJob(id=job_id, camera_id=cid, state="stopped", started_at=at+timedelta(seconds=1)))
            path = tmp_path / f"{label}.mkv"
            path.write_bytes(b"synthetic media metadata")
            s = RecordingSegment(job_id=job_id, camera_id=cid, file_path=str(path), relative_path=path.name,
                archive_root_id=root.id, archive_root_resolution_status="resolved", status="finalized",
                started_at=at+timedelta(seconds=first_frame), ended_at=at+timedelta(seconds=20),
                finalized_at=at+timedelta(seconds=21), duration_sec=17, size_bytes=path.stat().st_size)
            db.add(s)
            db.flush()
            return job_id, s.id

        # A nearer file without a matching receipt is not evidence.
        wrong_segment = make_job(2, "unrelated", 2.75)[1]
        jobs = {row.id: make_job(row.id, f"matched-{row.id}", 3) for row in cameras}

        class AuditOutput:
            def execute(self, sql, entries):
                event_type = "recorder.group_trigger"
                assert f"'{event_type}'" in str(sql)
                for entry in entries:
                    db.add(AuditEvent(id=entry["id"], category="recorder", event_type=event_type, severity="info",
                                      message_ru="", message_en="", target_type="camera", target_id=entry["camera_id"],
                                      created_at=at+timedelta(seconds=2.25),
                                      event_metadata=json.loads(entry["metadata"])))

        store = RecordingJobStore(None, "fixture", None, None, str, None, None)
        for row in cameras[:2]:
            receipts = window.writer_triggers(row, episode_key=episode, writer_started=start)
            store._record_group_triggers(AuditOutput(), SimpleNamespace(camera_id=row.id, camera_name=f"Camera {row.id}"),
                                         jobs[row.id][0], receipts)
            assert window.writer_triggers(row, episode_key=episode, writer_started=start, saved=set(receipts)) == ()

        # AI joins after its group writer was launched but before the first
        # playable frame. A later positive frame must not replace the event.
        ai = SimpleNamespace(activity=epoch+2, recent_event_starts=(epoch+1.5,))
        triggers = source_triggers(cameras[2], ai, now, source_activity(cameras[2], ai, now))
        window.reconcile(settings, [ai.activity], now=now, clock=101.25, boot=epoch-5, camera_triggers=triggers)
        receipts = window.writer_triggers(cameras[2], episode_key=episode, writer_started=start)
        assert receipts == ((epoch+1.5, "ai"),)
        store._record_group_triggers(AuditOutput(), SimpleNamespace(camera_id=3, camera_name="Camera 3"), jobs[3][0], receipts)

        def history(cid, when, *, is_ai=False, last_seen=None):
            stamp = at+timedelta(seconds=when)
            meta = {"occurred_at": stamp.isoformat()+"Z"}
            if is_ai:
                meta["origin"] = AI_ORIGIN
            if last_seen is not None:
                meta["last_seen_at"] = (at+timedelta(seconds=last_seen)).isoformat()+"Z"
            identifier = str(uuid4())
            db.add(AuditEvent(id=identifier, category=CATEGORY, event_type="camera.motion", severity="info",
                message_ru="", message_en="", target_type="camera", target_id=str(cid), target_name=f"Camera {cid}",
                created_at=stamp, event_metadata=meta))
            return identifier

        for cid, delay, ai_event in ((1, 0, False), (2, 0, False), (3, 1.5, True)):
            expected[history(cid, delay, is_ai=ai_event)] = jobs[cid][1]
        # No accepting pulse, or wrong source, must not open a clip merely
        # because the notification's state was observed later in this episode.
        unmatched = [history(1, -.25, last_seen=1), history(3, 1.5)]
        db.commit()

    for identifier, segment in expected.items():
        event = f"/camera-events/{identifier}"
        response = client.get(event + "/workspace-target", params={"mode": "recordings"})
        assert response.status_code == 200, response.text
        recordings = response.json()
        assert recordings["segments"][0]["segment_id"] == segment
        feed = client.get(event + "/workspace-target", params={"mode": "chronology"}).json()
        direct = client.get(event + "/target", params={"mode": "archive"}).json()
        evidence = client.get(event + "/evidence").json()["archive"]
        assert feed["playback_ref"] == direct["playback_ref"] == evidence["playback_ref"] == recordings["playback_ref"]
        params = {"camera_id": feed["camera_id"], "ts": feed["timestamp_utc"]}
        found = client.get("/chronology/playback", params={**params, "playback_ref": feed["playback_ref"]})
        assert found.status_code == 200 and found.json()["segment_id"] == segment, found.text
        if feed["camera_id"] == 2:
            assert client.get("/chronology/playback", params=params).json()["segment_id"] == wrong_segment
            wrong_camera = client.get("/chronology/playback", params={**params, "camera_id": 1,
                                                                      "playback_ref": feed["playback_ref"]})
            assert wrong_camera.status_code == 404
            before = client.get("/chronology/playback", params={**params, "ts": at.isoformat() + "Z",
                                                               "playback_ref": feed["playback_ref"]})
            assert before.status_code == 404
            wrong_root = client.get("/chronology/playback", params={**params, "playback_ref": f"segment:{segment}:root:other"})
            assert wrong_root.status_code == 404
            exact = {**params, "playback_ref": feed["playback_ref"]}
            with factory() as db:
                viewer = db.get(User, 1)
                viewer.role = "viewer"
                db.commit()
            assert client.get("/chronology/playback", params=exact).status_code == 403
            with factory() as db:
                db.get(User, 1).role = "operator"
                removed = db.get(RecordingSegment, segment)
                removed.status = "deleted"
                removed.deleted_at = at + timedelta(seconds=25)
                db.commit()
            assert client.get("/chronology/playback", params=exact).status_code == 404
            assert client.get("/chronology/playback", params=params).json()["segment_id"] == wrong_segment
    for identifier in unmatched:
        assert client.get(f"/camera-events/{identifier}/evidence").json()["archive"]["state"] == "unavailable"


def test_group_receipts_cannot_follow_a_later_episode_or_manual_pause():
    row = SimpleNamespace(id=1, recording_signal_state={})
    window = GroupWindow()
    settings = GroupSettings(1, 0, 60, 1000)
    window.reconcile(settings, [1001], now=1002, clock=2, boot=1000, camera_triggers=[(1001, 1, "camera")])
    old_episode = window.episode_key
    assert window.writer_triggers(row, episode_key=old_episode, writer_started=1002)
    row.recording_signal_state = {"recording_cutoff_at": "1970-01-01T00:16:42Z"}
    assert window.writer_triggers(row, episode_key=old_episode, writer_started=1002) == ()
    window.reconcile(settings, [1062], now=1063, clock=63, boot=1000, camera_triggers=[(1062, 1, "camera")])
    assert window.writer_triggers(row, episode_key=old_episode, writer_started=1063) == ()
    assert window.writer_triggers(row, episode_key=window.episode_key, writer_started=1063) == ((1062, "camera"),)


@pytest.mark.skipif(not os.getenv("KMVMS_STAGE2_POSTGRES_URL"), reason="owned isolated PostgreSQL required")
def test_group_receipts_commit_with_writer_and_retry_without_duplicate_rows(history_database):
    job_id = str(uuid4())
    with Session(history_database) as db:
        at = db.execute(text("SELECT timezone('UTC', NOW())")).scalar_one()
        db.add(Camera(id=1, name="Fixture", storage_folder_name="fixture", host="192.0.2.1", port=554,
                      protocol="rtsp", enabled=True))
        db.flush()
        db.add(RecordingJob(id=job_id, camera_id=1, state="idle", started_at=at))
        db.commit()

    job = SimpleNamespace(camera_id=1, camera_name="Fixture", db_job_id=job_id)
    store = RecordingJobStore(history_database, "fixture", None, None, str, None, lambda *a, **kw: None)
    epoch = at.replace(tzinfo=timezone.utc).timestamp()
    opened = (epoch, "camera")
    later = (epoch + .25, "camera")
    # Simulate failure after the UPDATE: neither the state nor the first
    # receipt can escape the transaction on an invalid batch.
    with pytest.raises(ValueError, match="invalid_recording_trigger"):
        store.update_recording_job(job, state="starting", group_triggers=(opened, (epoch, "invalid")))
    with Session(history_database) as db:
        assert db.get(RecordingJob, job_id).state == "idle"
        assert db.query(AuditEvent).count() == 0

    store.update_recording_job(job, state="starting", group_triggers=(opened,))
    store.record_group_triggers(job, (opened, later))
    store.record_group_triggers(job, (later,))
    with Session(history_database) as db:
        assert db.get(RecordingJob, job_id).state == "starting"
        receipts = db.query(AuditEvent).filter_by(category="recorder", event_type="recorder.group_trigger").all()
        assert len(receipts) == 2
        assert {row.target_id for row in receipts} == {"1"}
        assert {row.event_metadata["recording_job_id"] for row in receipts} == {job_id}
        assert {row.event_metadata["recording_trigger_at"] for row in receipts} == {epoch, epoch+.25}
