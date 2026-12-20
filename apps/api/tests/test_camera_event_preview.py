import shutil
import subprocess
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.models import AuditEvent, Camera, RecordingSegment
from app.services import camera_event_frames as frames
from app.services import ai_event_history as history, camera_events as events
from app.services.camera_event_clock import frame_moment, reference_clock, reply_clock
from app.services.camera_event_frame_work import ARCHIVE, FAST_CAPTURE_SECONDS, FRAME_WORK_CATEGORY, stage_archive_frame
from app.services.camera_events_worker import camera_receiving_revision
from test_ai_event_stage9 import api, archive_segment  # noqa: F401
from test_stage14_history_large_totals_postgres import history_database  # noqa: F401


def test_hls_snapshot_seeks_inside_covering_segment_and_rejects_a_wide_gap(tmp_path):
    playlist = tmp_path / "index.m3u8"
    for name in ("before", "after", "later", "far"):
        (tmp_path / (name + ".ts")).touch()
    playlist.write_text("""#EXTM3U
#EXTINF:4.0,
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:04:58.010Z
before.ts
#EXTINF:2.0,
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:05:04.010Z
later.ts
#EXTINF:2.0,
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T20:05:00.010+05:00
after.ts
#EXTINF:2.0,
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:05:06.010Z
far.ts
""", encoding="utf-8")
    stamp = datetime(2026, 11, 19, 15, 5, tzinfo=timezone.utc)
    assert frames.hls_segment(playlist, stamp) == (tmp_path / "before.ts", 1.99)
    (tmp_path / "before.ts").unlink()
    assert frames.hls_segment(playlist, stamp) == (tmp_path / "after.ts", 0)
    (tmp_path / "after.ts").unlink()
    assert frames.hls_segment(playlist, stamp) is None


def test_busy_camera_photo_workers_keep_eligible_requests_and_correct_future_clock(monkeypatch):
    stamp = datetime(2026, 11, 24, 15, 5, tzinfo=timezone.utc)
    launched = []

    class Thread:
        def __init__(self, *, target, args, **_):
            self.args = args

        def start(self):
            launched.append(self.args[0])

    monkeypatch.setattr(frames, "utc_now", lambda: stamp)
    monkeypatch.setattr(frames, "_active", set())
    monkeypatch.setattr(frames, "_pending", [])
    monkeypatch.setattr(frames.threading, "Thread", Thread)
    for camera in (1, 2, 3, 1):
        frames.queue_frame(camera, str(camera), "rev", stamp + timedelta(seconds=20), stamp)
    assert [item.camera_id for item in launched] == [1, 2]
    assert all(item.occurred == stamp for item in launched)
    assert all(item.expires == stamp + timedelta(seconds=4) for item in launched)
    assert [item.camera_id for item in frames._pending] == [3, 1]
    with frames._lock:
        frames._active.discard(1)
        frames._start_pending()
    assert [item.camera_id for item in launched] == [1, 2, 3]
    assert [item.camera_id for item in frames._pending] == [1]


STAMP = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("offset", (-5.7, 5.2))
def test_reply_clock_corrects_slow_and_fast_devices_without_eating_real_delivery_time(offset):
    received = STAMP + timedelta(seconds=5)
    device_reply = received + timedelta(seconds=offset)
    camera_event = STAMP + timedelta(seconds=offset)
    clock = reply_clock(device_reply, received - timedelta(seconds=50), received, 50, 100)
    # Receipt of the reply is not the occurrence, and neither is the midpoint
    # of this 50-second long poll.
    assert frame_moment(camera_event, received, clock) == (STAMP, True)


def test_short_clock_sample_is_reused_and_bad_or_discontinuous_clocks_do_not_seek_old_video():
    pre = STAMP - timedelta(seconds=10)
    sample = reference_clock(pre - timedelta(seconds=5), pre - timedelta(seconds=.02),
                             pre + timedelta(seconds=.02), .04, 70)
    received = STAMP + timedelta(seconds=5)
    clock = reply_clock(None, received - timedelta(seconds=20), received, 20, 85, reference=sample)
    assert frame_moment(STAMP - timedelta(seconds=5), received, clock) == (STAMP, True)
    stale = reply_clock(None, received - timedelta(seconds=20), received, 20, 300, reference=sample)
    assert frame_moment(STAMP - timedelta(seconds=5), received, stale) == (None, False)
    step = reply_clock(received, received - timedelta(seconds=20), received, 20, 85, reference=sample)
    assert frame_moment(STAMP - timedelta(seconds=5), received, step) == (None, False)
    assert frame_moment(None, received) == (received, True)
    assert frame_moment(received - timedelta(seconds=.3), received) == (received - timedelta(seconds=.3), True)
    assert frame_moment(received + timedelta(seconds=7), received) == (None, False)


def test_calibrated_delayed_signal_still_searches_its_original_time():
    received = STAMP + timedelta(seconds=75)
    clock = reply_clock(received - timedelta(seconds=4), received - timedelta(seconds=50), received, 50, 100)
    assert frame_moment(STAMP - timedelta(seconds=4), received, clock) == (STAMP, True)


def test_old_unavailable_frame_never_opens_a_new_camera_stream(monkeypatch, tmp_path):
    from app.core.config import settings

    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    monkeypatch.setattr(frames, "utc_now", lambda: STAMP + timedelta(seconds=5))
    monkeypatch.setattr(frames, "run_ffmpeg", lambda *a, **kw: pytest.fail("the subject can already have left"))
    camera = SimpleNamespace(id=1, default_live_stream="sub", rtsp_sub_url="rtsp://192.0.2.10/fixture",
                             recording_policy=None, rtsp_transport="tcp")
    assert frames.capture(camera, STAMP, STAMP + timedelta(seconds=9)) == b""


def test_economical_mode_keeps_its_no_new_connection_rule(monkeypatch, tmp_path):
    from app.core.config import settings

    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    monkeypatch.setattr(frames, "utc_now", lambda: STAMP)
    monkeypatch.setattr(frames, "run_ffmpeg", lambda *a, **kw: pytest.fail("economical mode must not open RTSP"))
    camera = SimpleNamespace(id=1, default_live_stream="sub", rtsp_sub_url="rtsp://192.0.2.10/fixture",
                             recording_policy={"mode":"events", "profile":"economical"}, rtsp_transport="tcp")
    assert frames.capture(camera, STAMP, STAMP + timedelta(seconds=4)) == b""


def _movie(path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=red:s=128x72:r=10:d=2",
                    "-f", "lavfi", "-i", "color=lime:s=128x72:r=10:d=2",
                    "-f", "lavfi", "-i", "color=blue:s=128x72:r=10:d=4",
                    "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[out]",
                    "-map", "[out]", "-c:v", "libx264", "-threads", "1", "-g", "80", str(path)],
                   check=True, timeout=15)


def _green(jpeg):
    assert jpeg
    rgb = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "mjpeg", "-i", "pipe:0", "-vf", "scale=1:1",
                          "-pix_fmt", "rgb24", "-threads", "1", "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                         input=jpeg, capture_output=True, check=True, timeout=10).stdout
    assert len(rgb) == 3 and rgb[1] > 180 and rgb[0] < 40 and rgb[2] < 40


def test_ffmpeg_returns_event_pixels_not_segment_start_or_late_scene(tmp_path):
    part = tmp_path / "old.ts"
    _movie(part)
    playlist = tmp_path / "index.m3u8"
    playlist.write_text(f"#EXTM3U\n#EXTINF:8.0,\n#EXT-X-PROGRAM-DATE-TIME:{STAMP.isoformat()}\nold.ts\n", encoding="utf-8")
    target = frames.hls_segment(playlist, STAMP + timedelta(seconds=2.5))
    assert target == (part, 2.5)
    _green(frames._from_timed_file(*target, frames.utc_now() + timedelta(seconds=4), short_segment=True))


def test_snapshot_uses_timed_recorder_video_before_online_or_new_rtsp(monkeypatch, tmp_path):
    from app.core.config import settings
    from app.services.recorder_event_still import RecorderWindow

    video = tmp_path / "recorder.mkv"
    _movie(video)
    data = video.read_bytes()
    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    monkeypatch.setattr(frames, "hls_segment", lambda *_a, **_kw: pytest.fail("Recorder already has the moment"))
    monkeypatch.setattr(frames, "event_window", lambda *_a, **_kw: (RecorderWindow("matroska", 2.5, 3.0, data), True))
    camera = SimpleNamespace(id=1, default_live_stream="sub", rtsp_sub_url="rtsp://192.0.2.10/online",
                             default_record_stream="main", rtsp_main_url="rtsp://192.0.2.10/recording",
                             recording_policy={"mode": "continuous"}, rtsp_transport="tcp")
    now = frames.utc_now()
    _green(frames.capture(camera, now - timedelta(seconds=3), now + timedelta(seconds=3), received=now))


def test_cold_scheduled_snapshot_never_duplicates_an_existing_live_source(monkeypatch, tmp_path):
    from app.core.config import settings
    from app.services.live_engine import manager
    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    monkeypatch.setattr(frames, "utc_now", lambda: STAMP)
    monkeypatch.setattr(frames, "event_window", lambda *_a, **_kw: (None, False))
    monkeypatch.setattr(manager, "has_camera_input", lambda _: True)
    monkeypatch.setattr(frames, "run_ffmpeg", lambda *_a, **_kw: pytest.fail("Never duplicate an open source"))
    camera = SimpleNamespace(id=1, default_live_stream="sub", rtsp_sub_url="rtsp://192.0.2.10/fixture",
                             recording_policy={"mode": "scheduled"}, rtsp_transport="tcp")
    assert not frames.capture(camera, STAMP, STAMP + timedelta(seconds=4), cold=True, received=STAMP)


def test_ai_late_photo_updates_same_event_without_new_unread_revision(api, tmp_path, monkeypatch):
    from app.services import recording_storage
    from app.services.ai_event_history import ORIGIN

    client, factory, _ = api
    identifier = str(uuid.uuid4())
    video = tmp_path / "ai-fallback.mkv"
    _movie(video)
    target = STAMP + timedelta(seconds=2.5)
    received = STAMP + timedelta(seconds=6)
    monkeypatch.setattr(frames, "utc_now", lambda: received)
    monkeypatch.setattr(frames, "SessionLocal", factory)
    segment_id = archive_segment(factory, start=STAMP.replace(tzinfo=None),
                                 end=(STAMP+timedelta(seconds=8)).replace(tzinfo=None))
    monkeypatch.setattr(recording_storage, "resolve_segment_file_path",
                        lambda _db, segment, **_: video if segment.id == segment_id else None)
    with factory() as db:
        camera = db.get(Camera, 7)
        camera.recording_policy = {"schema_version": 1, "revision": 3, "mode": "continuous", "source": "ai", "profile": "none"}
        db.add(AuditEvent(id=identifier, category=events.CATEGORY, event_type="camera.person",
                          created_at=received.replace(tzinfo=None), target_type="camera", target_id="7",
                          severity="info", message_ru="", message_en="",
                          event_metadata={"origin": ORIGIN, "ai_snapshot": False, "photo_pending": True}))
        events.touch_attention(db, unread_delta=1, history_delta=1)
        stage_archive_frame(db, camera_id=7, event_id=identifier, revision="3", occurred=target,
                            received=received, segment_minutes=5, ai=True)
        db.commit()
        before = dict(events.attention_metadata(db))
        job = db.query(AuditEvent).filter_by(event_type=ARCHIVE).one()
        request = frames.archive_request(job)
    frames._work(request)
    response = client.get(f"/camera-events/{identifier}/snapshot")
    assert response.status_code == 200
    _green(response.content)
    with factory() as db:
        after = events.attention_metadata(db)
        assert after["unread_count"] == before["unread_count"]
        assert after["revision"] == before["revision"]
        assert after["generation"] != before["generation"]
        assert events.event_query(db).count() == 1
        assert db.query(AuditEvent).filter_by(event_type=ARCHIVE).count() == 0


def test_finalization_rearms_only_stills_covered_by_this_archive_file(history_database, monkeypatch, tmp_path):
    from sqlalchemy.orm import Session
    from recorder_core.archive_still_wake import rearm_stills

    monkeypatch.setenv("AI_EVENT_ROOT", str(tmp_path))
    now = frames.utc_now()
    base = now - timedelta(seconds=40)
    requests = [(7, base + timedelta(seconds=3)), (7, base + timedelta(seconds=30)), (8, base + timedelta(seconds=3))]
    incoming = [str(uuid.uuid4()) for _ in requests]
    with Session(history_database) as db:
        for event_id, (cam, moment) in zip(incoming, requests):
            stage_archive_frame(db, camera_id=cam, event_id=event_id, revision="rev",
                                occurred=moment, received=now, segment_minutes=5)
        db.commit()
        with history_database.begin() as conn:
            assert rearm_stills(conn, 7, base.replace(tzinfo=None), (base+timedelta(seconds=10)).replace(tzinfo=None))
        jobs = {row.target_id: row for row in history._work_items(db).all()}
        assert jobs[incoming[0]].created_at < now.replace(tzinfo=None) + timedelta(seconds=2)
        assert all(jobs[event_id].created_at >= now.replace(tzinfo=None) + timedelta(seconds=4)
                   for event_id in incoming[1:])


@pytest.mark.parametrize("fast_capture", [False, True])
def test_exact_archive_frame_is_durable_and_fast_success_consumes_the_job(api, tmp_path, monkeypatch, fast_capture):
    client, factory, _ = api
    clip = tmp_path / "fixture.mkv"
    _movie(clip)
    identifier = str(uuid.uuid4())
    target = STAMP + timedelta(seconds=2.5)  # Green only from 2s to 4s.
    received = STAMP + timedelta(seconds=7)  # Blue after 4s; live is wrong.
    monkeypatch.setattr(frames, "utc_now", lambda: received)
    monkeypatch.setattr(frames, "SessionLocal", factory)
    monkeypatch.setattr(frames, "_active", set())
    monkeypatch.setattr(frames, "_pending", [])
    monkeypatch.setattr(frames, "_archive_pending", [])
    monkeypatch.setattr(frames, "_archive_active", None)

    with factory() as db:
        camera = db.get(Camera, 7)
        camera.protocol = "onvif"
        camera.events_enabled = True
        camera.recording_policy = {"schema_version": 1, "mode": "events", "source": "camera", "profile": "full_quality"}
        revision = camera_receiving_revision(camera)
        db.add(AuditEvent(id=identifier, category=events.CATEGORY, event_type="camera.intrusion",
                          created_at=received.replace(tzinfo=None), target_type="camera", target_id="7",
                          severity="info", message_ru="", message_en="", event_metadata={}))
        stage_archive_frame(db, camera_id=7, event_id=identifier, revision=revision, occurred=target,
                            received=received, segment_minutes=camera.segment_minutes)
        db.commit()

    def run_fast():
        frames._work(frames.PendingFrame(7, identifier, revision, target, received, received+timedelta(seconds=4)))

    if fast_capture:
        monkeypatch.setattr(frames, "capture",
            lambda *_a, **_kw: frames._from_timed_file(clip, 2.5, received + timedelta(seconds=4)))
        run_fast()
        response = client.get(f"/camera-events/{identifier}/snapshot")
        assert response.status_code == 200
        _green(response.content)
        with factory() as db:
            assert db.query(AuditEvent).filter_by(event_type=ARCHIVE).count() == 0
            assert events.event_query(db).count() == 1
        return
    run_fast()
    assert client.get(f"/camera-events/{identifier}/snapshot").status_code == 404
    with factory() as db:
        job = db.query(AuditEvent).filter_by(category=FRAME_WORK_CATEGORY, event_type=ARCHIVE).one()
        assert job.target_id == identifier
    run_fast()
    ready = []
    monkeypatch.setattr(frames, "queue_archive_frames", ready.extend)
    early = received.replace(tzinfo=None)
    with factory() as db:
        history._process_frame_jobs(db, now=early)
    assert not ready  # Do not compete for a worker during the fast window.
    poll = early + timedelta(seconds=FAST_CAPTURE_SECONDS)
    with factory() as db:
        history._process_frame_jobs(db, now=poll)
    assert len(ready) == 1
    frames._work(ready.pop())  # Recording is not finalized yet; leave the retry.
    with factory() as db:
        assert db.query(AuditEvent).filter_by(event_type=ARCHIVE).count() == 1
        history._process_frame_jobs(db, now=poll+timedelta(seconds=1))
    assert not ready

    segment_id = archive_segment(factory, start=STAMP.replace(tzinfo=None),
                                 end=(STAMP+timedelta(seconds=8)).replace(tzinfo=None))
    from app.services import recording_storage
    def resolve(_db, segment, *, require_exists):
        assert require_exists and segment.id == segment_id
        return clip
    monkeypatch.setattr(recording_storage, "resolve_segment_file_path", resolve)
    at = poll + timedelta(seconds=45)
    monkeypatch.setattr(frames, "utc_now", lambda: at.replace(tzinfo=timezone.utc))
    with factory() as db:
        history._process_frame_jobs(db, now=at)
    frames._work(ready.pop())
    response = client.get(f"/camera-events/{identifier}/snapshot")
    assert response.status_code == 200
    _green(response.content)
    with factory() as db:
        assert db.query(AuditEvent).filter_by(event_type=ARCHIVE).count() == 0
        assert events.event_query(db).count() == 1


def test_postgres_archive_covers_exact_moment_and_never_uses_a_later_segment(history_database, monkeypatch, tmp_path):
    from sqlalchemy.orm import Session
    from app.services import recording_storage

    target = STAMP.replace(tzinfo=None)
    notified = STAMP + timedelta(seconds=4)
    request = frames.PendingFrame(7, str(uuid.uuid4()), "rev", STAMP, notified, notified+timedelta(seconds=4))
    release_path = tmp_path / "archive.mkv"
    seen = []
    with Session(history_database) as db:
        for camera_id in (7,8):
            db.add(Camera(id=camera_id, name=str(camera_id), storage_folder_name=str(camera_id),
                          host="camera.invalid", port=554, protocol="onvif"))
        db.flush()

        def part(camera_id, before, after):
            return RecordingSegment(camera_id=camera_id, started_at=target+timedelta(seconds=before),
                ended_at=target+timedelta(seconds=after), finalized_at=target+timedelta(seconds=10),
                file_path="fixture.mkv", status="finalized", source="recorder", ownership="KM VMS")

        expected = part(7,-2,2)
        db.add_all([expected, part(7,-1,0), part(7,1,2), part(8,0,2)])
        db.commit()
        def resolve(_db, segment, *, require_exists):
            assert require_exists
            seen.append(segment.id)
            return release_path
        monkeypatch.setattr(recording_storage, "resolve_segment_file_path", resolve)
        assert frames._archive_media(db, request) == (release_path, 2)
        assert seen == [expected.id]


def test_new_packets_retry_same_instant_without_redecoding_identical_input(tmp_path, monkeypatch):
    from app.core.config import settings
    from app.services.recorder_event_still import RecorderWindow
    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    camera = SimpleNamespace(id=1, recording_policy={"mode": "events", "profile": "full_quality"})
    reads, decodes, trace = [], [], {}
    elapsed = [0.]
    monkeypatch.setattr(frames, "time", SimpleNamespace(monotonic=lambda: elapsed[0],
                        sleep=lambda delta: elapsed.__setitem__(0, elapsed[0] + delta)))
    monkeypatch.setattr(frames, "utc_now", lambda: STAMP + timedelta(seconds=elapsed[0]))

    def read(_root, _camera, at, **kw):
        reads.append(at)
        assert not kw["after"]
        kw["trace"]["tail"] = 1 if elapsed[0] < .8 else 2
        return RecorderWindow("matroska", 1., 1.5, bytes([len(reads)])), True

    def decode(window, deadline):
        assert deadline == STAMP + timedelta(seconds=2)
        decodes.append(window.data)
        return b"correct JPEG" if elapsed[0] >= .8 else b""

    monkeypatch.setattr(frames, "event_window", read)
    monkeypatch.setattr(frames, "_from_recorder", decode)
    target = STAMP - timedelta(milliseconds=30)
    assert frames.capture(camera, target, STAMP + timedelta(seconds=4), received=STAMP, trace=trace) == b"correct JPEG"
    assert set(reads) == {target} and len(decodes) == trace["decodes"] == 2
    assert trace["reads"] > trace["decodes"] and elapsed[0] < 2


def test_archive_gap_must_not_substitute_unrelated_later_scene(tmp_path):
    if not shutil.which("ffmpeg"):
        pytest.skip("FFmpeg required")
    path = tmp_path / "gap.mkv"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
                    "-i", "color=lime:s=128x72:r=10:d=5", "-vf", "select=not(between(t\\,1\\,3))",
                    "-fps_mode", "vfr", "-threads", "1", "-c:v", "libx264", str(path)],
                   timeout=10, check=True)
    assert frames._from_timed_file(path, 1.25, frames.utc_now()+timedelta(seconds=3)) == b""
    _green(frames._from_timed_file(path, 3.25, frames.utc_now()+timedelta(seconds=3)))
