"""JPEG scheduling on an isolated inbox and database."""
import json
import os
import threading
import time
import uuid
from datetime import timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models import AuditEvent
from app.services import ai_event_history as history, camera_event_frames as frames, camera_events as events
from app.services.camera_event_frame_work import ARCHIVE, DELETE, FAST_CAPTURE_SECONDS, stage_archive_frame, stage_deletions
from test_ai_event_stage9 import api, jpeg, offer  # noqa: F401


def wait_until(condition, timeout=3):
    expires = time.monotonic() + timeout
    while time.monotonic() < expires and not condition():
        time.sleep(.015)
    assert condition()


@pytest.fixture
def intake(monkeypatch):
    monkeypatch.setattr(history, "_thread", None)
    for key in ("_stop", "_wake", "_jobs_changed", "_inbox_changed"):
        monkeypatch.setattr(history, key, threading.Event())
    yield
    history.stop()
    if history._thread:
        assert not history._thread.is_alive()


def publish(identifier, captured, jpeg):
    directory = history.root() / "inbox"
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f"{identifier.hex}.part"
    packet = {"v": 1, "camera_id": 7, "revision": 2, "captured": captured.timestamp(),
              "rule_id": "gate", "condition": "exit", "objects": ["person"]}
    temporary.write_bytes(json.dumps(packet).encode() + b"\n" + jpeg)
    final = temporary.with_suffix(".evt")
    os.replace(temporary, final)
    return final


def test_idle_intake_waits_and_atomic_rename_delivers_the_actual_jpeg(api, jpeg, intake, monkeypatch):
    pytest.importorskip("watchfiles")
    client, factory, _ = api
    monkeypatch.setattr(history, "SessionLocal", factory)
    monkeypatch.setattr(history, "_NO_WATCH_PROBE_SECONDS", 15)
    seen = {"scan": 0, "jobs": 0}
    waits = []
    drain, check_jobs = history._drain_inbox, history._frame_job_delay

    class Wake(threading.Event):
        def wait(self, timeout=None):
            waits.append(timeout)
            return super().wait(timeout)

    def scanned():
        seen["scan"] += 1
        return drain()

    def checked():
        seen["jobs"] += 1
        return check_jobs()

    monkeypatch.setattr(history, "_drain_inbox", scanned)
    monkeypatch.setattr(history, "_frame_job_delay", checked)
    monkeypatch.setattr(history, "_wake", Wake())
    history.start()
    wait_until(lambda: seen == {"scan": 2, "jobs": 1})  # First scan + watcher registration.
    assert any(timeout > 20 for timeout in waits)
    time.sleep(.35)
    assert seen == {"scan": 2, "jobs": 1}
    identifier = uuid.uuid4()
    ready = publish(identifier, events.now_utc().replace(tzinfo=timezone.utc), jpeg)
    wait_until(lambda: not ready.exists())
    response = client.get(f"/camera-events/{identifier}/snapshot")
    assert response.status_code == 200 and response.content == jpeg
    assert client.get("/camera-events").json()["unread_count"] == 1
    assert seen["scan"] == 3 and seen["jobs"] == 1


def test_fallback_and_restart_recover_inbox_backlog_and_a_job_without_a_pulse(api, jpeg, intake, monkeypatch):
    client, factory, _ = api
    monkeypatch.setattr(history, "_observe_inbox", lambda *_: None)
    monkeypatch.setattr(history, "_SAFETY_PROBE_SECONDS", .30)
    monkeypatch.setattr(history, "_NO_WATCH_PROBE_SECONDS", .15)
    monkeypatch.setattr(history, "_FAILED_RETRY_SECONDS", .20)
    monkeypatch.setattr(history, "_INBOX_BATCH", 1)
    monkeypatch.setattr(history, "SessionLocal", factory)
    arrived = events.now_utc().replace(tzinfo=timezone.utc)
    published = [publish(uuid.uuid4(), arrived - timedelta(seconds=165 - ix * 75), jpeg) for ix in range(3)]
    original_ingest = history.ingest
    faults = []

    def ingest(db, path):
        if not faults:
            faults.append(path)
            raise RuntimeError("transient fixture failure")
        return original_ingest(db, path)

    monkeypatch.setattr(history, "ingest", ingest)
    history.start()
    wait_until(lambda: not any(path.exists() for path in published))
    assert faults == [published[0]]
    history.stop()
    assert client.get("/camera-events").json()["history_count"] == 3
    first = uuid.uuid4()
    fourth = publish(first, arrived, jpeg)  # Same window: no new history row on restart.
    orphan = str(uuid.uuid4())
    frame = history.frame_path(orphan)
    frame.write_bytes(jpeg)
    history.start()
    wait_until(lambda: not fourth.exists())
    with factory() as db:
        assert stage_deletions(db, [SimpleNamespace(id=orphan, event_metadata={"ai_snapshot": True})], events.now_utc())
        db.commit()  # Intentionally no notification.
    wait_until(lambda: not frame.exists())
    history.stop()
    assert client.get("/camera-events").json()["history_count"] == 3


def test_jobs_wait_until_due_and_do_not_claim_more_archive_rows_than_have_space(api, monkeypatch):
    _, factory, _ = api
    monkeypatch.setattr(history, "SessionLocal", factory)
    monkeypatch.setattr(frames, "_archive_pending", [])
    now = events.now_utc()
    instant = now.replace(tzinfo=timezone.utc)
    monkeypatch.setattr(events, "now_utc", lambda: now)
    ids = [str(uuid.uuid4()) for _ in range(9)]
    with factory() as db:
        for key in ids:
            stage_archive_frame(db, camera_id=7, event_id=key, revision="r", occurred=instant, received=instant, segment_minutes=1)
        db.commit()
    assert history._frame_job_delay() == FAST_CAPTURE_SECONDS
    now += timedelta(seconds=FAST_CAPTURE_SECONDS)
    delivered = []
    monkeypatch.setattr(frames, "queue_archive_frames", delivered.extend)
    monkeypatch.setattr(frames, "archive_queue_capacity", lambda: 2)
    assert history._frame_job_delay() == history._BACKLOG_DELAY_SECONDS
    assert len(delivered) == 2
    with factory() as db:
        assert history._work_items(db).filter(AuditEvent.created_at <= now).count() == 7
    monkeypatch.setattr(frames, "archive_queue_capacity", lambda: 0)
    assert history._frame_job_delay() == history._SAFETY_PROBE_SECONDS
    assert len(delivered) == 2


def test_housekeeping_still_runs_with_a_full_archive_queue_and_keeps_restored_evidence(api, jpeg, monkeypatch):
    _, factory, _ = api
    monkeypatch.setattr(history, "SessionLocal", factory)
    monkeypatch.setattr(frames, "archive_queue_capacity", lambda: 0)
    retained, okay_to_clean = [str(uuid.uuid4()) for _ in range(2)]
    now = events.now_utc()
    for key in (retained, okay_to_clean):
        path = history.frame_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(jpeg)
    with factory() as db:
        db.add(AuditEvent(id=retained, category=events.CATEGORY, event_type="camera.intrusion",
                          severity="info", message_ru="", message_en="", event_metadata={"ai_snapshot": True}))
        stage_deletions(db, [SimpleNamespace(id=key, event_metadata={"ai_snapshot": True})
                             for key in (retained, okay_to_clean)], now)
        instant = now.replace(tzinfo=timezone.utc)
        stage_archive_frame(db, camera_id=7, event_id=okay_to_clean, revision="r", occurred=instant,
                            received=instant-timedelta(seconds=5), segment_minutes=1)
        db.commit()
    assert history._frame_job_delay() == history._SAFETY_PROBE_SECONDS
    assert history.frame_path(retained).read_bytes() == jpeg
    assert not history.frame_path(okay_to_clean).exists()
    with factory() as db:
        assert [row.event_type for row in history._work_items(db)] == [ARCHIVE]


def test_opening_a_slot_in_a_full_archive_queue_wakes_the_dispatcher(intake, monkeypatch):
    class FrameThread:
        def __init__(self, **_):
            pass

        def start(self):
            pass

    now = frames.utc_now()
    monkeypatch.setattr(frames, "_active", set())
    monkeypatch.setattr(frames, "_archive_active", None)
    monkeypatch.setattr(frames, "_pending", [])
    monkeypatch.setattr(frames, "_archive_pending", [
        frames.PendingFrame(index, str(index), "rev", now, now, now+timedelta(minutes=2), archive_job=f"job-{index}")
        for index in range(1, frames.MAX_PENDING+1)
    ])
    monkeypatch.setattr(frames, "threading", SimpleNamespace(Thread=FrameThread))
    assert frames.archive_queue_capacity() == 0
    with frames._lock:
        frames._start_pending()
    assert history._jobs_changed.is_set() and history._wake.is_set()
    assert frames.archive_queue_capacity() == 1


def test_slow_archive_does_not_consume_slots_for_new_photos(intake, monkeypatch):
    seen = []

    class FrameThread:
        def __init__(self, *, args, **_):
            self.request = args[0]

        def start(self):
            seen.append(self.request.camera_id)

    now = frames.utc_now()
    monkeypatch.setattr(frames, "_active", set())
    monkeypatch.setattr(frames, "_archive_active", "busy-archive")
    monkeypatch.setattr(frames, "_pending", [])
    monkeypatch.setattr(frames, "_archive_pending", [])
    monkeypatch.setattr(frames, "threading", SimpleNamespace(Thread=FrameThread))
    for camera in (1, 2, 3):
        frames.queue_frame(camera, str(camera), "rev", now, now)
    assert seen == [1, 2]
    assert len(frames._pending) == 1
    assert frames._archive_active == "busy-archive"


def test_deletion_nudges_worker_after_commit_but_not_when_rolled_back(api, jpeg, monkeypatch):
    from app.services import audit_log

    _, factory, _ = api
    reported = []

    def notified():
        with factory() as db:
            reported.extend(row.target_id for row in history._work_items(db).filter_by(event_type=DELETE))

    monkeypatch.setattr(history, "wake_frame_jobs", notified)
    event_id, accepted = offer(api, jpeg=jpeg)
    assert accepted
    monkeypatch.setattr(audit_log, "create_event", lambda **kwargs: None)
    with factory() as db:
        with pytest.raises(RuntimeError, match="delete_audit_failed"):
            events.delete_camera_events(db, ids=[event_id], actor=SimpleNamespace())
        assert db.get(AuditEvent, event_id) is not None
        assert history._work_items(db).count() == 0
    assert reported == []
    with factory() as db:
        assert events.delete_camera_events(db, ids=[event_id]) == 1
    assert reported == [event_id]
