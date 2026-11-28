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
    assert frame_moment(None, received) == (received, False)
    assert frame_moment(received - timedelta(seconds=.3), received) == (received - timedelta(seconds=.3), True)
    assert frame_moment(received + timedelta(seconds=7), received) == (None, False)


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
