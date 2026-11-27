from datetime import datetime, timedelta, timezone

from app.services import camera_event_frames as frames
from app.services.camera_event_frames import forward_segment


def test_hls_snapshot_candidates_never_take_an_earlier_frame(tmp_path):
    playlist = tmp_path / "index.m3u8"
    for name in ("before", "after", "later", "far"):
        (tmp_path / (name + ".ts")).touch()
    playlist.write_text("""#EXTM3U
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:04:58.010Z
before.ts
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:05:04.010Z
later.ts
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T20:05:00.010+05:00
after.ts
#EXT-X-PROGRAM-DATE-TIME:2026-11-19T15:05:06.010Z
far.ts
""", encoding="utf-8")
    stamp = datetime(2026, 11, 19, 15, 5, tzinfo=timezone.utc)
    assert forward_segment(playlist, stamp) == tmp_path / "after.ts"
    (tmp_path / "after.ts").unlink()
    (tmp_path / "later.ts").unlink()
    assert forward_segment(playlist, stamp) is None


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
    assert [item.camera_id for item in frames._pending] == [3, 1]
    with frames._lock:
        frames._active.discard(1)
        frames._start_pending()
    assert [item.camera_id for item in launched] == [1, 2, 3]
    assert [item.camera_id for item in frames._pending] == [1]
