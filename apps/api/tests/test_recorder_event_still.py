import os
from io import BytesIO
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services import camera_event_frames as frames
from app.services.recorder_event_still import event_window
from recorder_core import still_source
from recorder_core.live_relay import RecorderRelay, _Clusters, _cluster_clock
from recorder_core.capture_clock import CaptureClock
from recorder_core.event_buffer import Feed, PacketBudget, Part, Sample
from recorder_core.segment_time import parse_segment_start_time, recording_zone


def _wire(*, red=2, gop=30, b_frames=3):
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", f"color=red:s=128x72:r=10:d={red}",
        "-f", "lavfi", "-i", "color=lime:s=128x72:r=10:d=2",
        "-f", "lavfi", "-i", "color=blue:s=128x72:r=10:d=2",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-threads", "1", "-g", str(gop), "-bf", str(b_frames),
        "-live", "1", "-cluster_time_limit", "250", "-f", "matroska", "pipe:1",
    ], timeout=15)


def _pixel(image):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
                           "-vf", "scale=1:1", "-threads", "1", "-pix_fmt", "rgb24",
                           "-frames:v", "1", "-f", "rawvideo", "pipe:1"], input=image,
                          capture_output=True, check=True, timeout=5).stdout


def test_capture_clock_tracks_drift_but_ignores_stalls_and_catchup_bursts():
    clock = CaptureClock()
    for i in range(1000):
        elapsed = i / 10
        clock.observe(elapsed * .98, elapsed, 1000 + elapsed, boundary=i % 10 == 0)
    assert clock.revision > 0
    assert abs(clock.offset + 99.9 * .98 - 1099.9) < .48
    before = clock.offset
    clock.observe(98, 120, 1120, boundary=True)  # stall
    for i in range(1, 200):
        clock.observe(98 + i / 10, 120 + i / 1000, 1120 + i / 1000, boundary=i % 10 == 0)
    assert clock.offset == before
    clock.observe(118, 120.2, 1125.2, boundary=True)  # NAS time changed, not the stream clock
    assert clock.offset == pytest.approx(before + 5)


def test_buffer_and_new_archive_share_the_verified_time_after_stale_calibration(tmp_path, monkeypatch):
    av = pytest.importorskip("av")
    from recorder_core import event_buffer

    feed = Feed(PacketBudget(), 7, None, "tcp", "sub", 30)
    legacy = Feed(PacketBudget(), 8, None, "tcp", "sub", 30)
    fixed_origin, shift = 1_800_000_000., 21.
    raw = _wire(red=7, gop=10, b_frames=0)
    actual_open = av.open
    clock = SimpleNamespace(monotonic=lambda: observed[0], time=lambda: fixed_origin + observed[0])
    observed = [0.]
    monkeypatch.setattr(event_buffer, "time", clock)

    with actual_open(BytesIO(raw), format="matroska") as source:
        class Reading:
            streams = source.streams

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def demux(self, streams):
                for index, packet in enumerate(source.demux(*streams), 1):
                    if packet.size and packet.pts is not None:
                        position = float(packet.pts * packet.time_base)
                        decode = float((packet.dts if packet.dts is not None else packet.pts) * packet.time_base)
                        # The camera resumes at the old media position and then
                        # advances normally, as did the offset seen on Dacha.
                        observed[0] = position + (shift if position >= 1. else 0.)
                        legacy.streams = {packet.stream.index: packet.stream}
                        legacy.pool.append(legacy, Sample(index, packet, fixed_origin + position, .1,
                                                          True, packet.is_keyframe, fixed_origin + decode))
                        yield packet

        with monkeypatch.context() as override:
            override.setattr(av, "open", lambda *_args, **_kwargs: Reading())
            feed._read(SimpleNamespace(stdout=object()), feed.serial)

        target = fixed_origin + shift + 7.4
        assert legacy.still_window(target) is None
        window = feed.still_window(target)
        assert window is not None
        deadline = frames.utc_now() + timedelta(seconds=4)
        red, green, blue = _pixel(frames._from_recorder(window, deadline))
        assert green > 170 and red < 50 and blue < 50

        groups = [group for group in feed.groups if group.samples[0].at <= target < group.video_end]
        assert len(groups) == 1 and groups[0].samples[0].clock_revision > 0
        group = groups[0]
        part = Part(tmp_path / "sample-%Y.mkv", "sub", group.samples[0], feed.streams, recording_zone())
        try:
            for sample in group.samples:
                part.write(sample)
        finally:
            part.close()
        path, = tmp_path.glob("*.mkv")
        indexed = parse_segment_start_time(path).replace(tzinfo=timezone.utc).timestamp()
        assert abs(indexed - (fixed_origin + shift + 7.)) < .2
        red, green, blue = _pixel(frames._from_timed_file(path, target - indexed,
                                                        frames.utc_now() + timedelta(seconds=4)))
        assert green > 170 and red < 50 and blue < 50


@pytest.mark.skipif(sys.platform != "linux", reason="Recorder production IPC is a private Linux socket")
def test_real_recorder_relay_returns_correct_past_scene_and_refuses_other_input(tmp_path, monkeypatch):
    preview = tmp_path / "p"
    root = preview / ".ai-events"
    history = still_source.RelayHistory()
    clusters = _Clusters()
    raw = _wire()
    epoch = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)
    for offset in range(0, len(raw), 97):
        for element in clusters.append(raw[offset:offset+97]):
            lo, hi = _cluster_clock(element, clusters.scale)
            history.add(clusters.header, lo, hi, element, epoch.timestamp() + hi)

    monkeypatch.setattr(still_source, "_server", None)
    camera = SimpleNamespace(id=13, rtsp_main_url="rtsp://192.0.2.1/fixture-a", rtsp_sub_url=None, rtsp_transport="tcp")
    close = still_source.register(root, camera.id, "main", camera.rtsp_main_url, "tcp",
                                  still_source.PRIORITY_RELAY, history.read)
    server = still_source._server
    try:
        window, active = event_window(preview, camera, epoch + timedelta(seconds=2.5), timeout=1.5)
        assert active and window
        image = frames._from_recorder(window, frames.utc_now() + timedelta(seconds=4))
        decoded = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
                                  "-vf", "scale=1:1", "-pix_fmt", "rgb24", "-threads", "1",
                                  "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                                 input=image, capture_output=True, check=True, timeout=5).stdout
        assert len(decoded) == 3 and decoded[1] > 170 and decoded[0] < 50 and decoded[2] < 50
        assert event_window(preview, camera, epoch - timedelta(seconds=3), timeout=1.5) == (None, True)
        camera.rtsp_main_url = "rtsp://192.0.2.1/fixture-other"
        assert event_window(preview, camera, epoch + timedelta(seconds=2.5), timeout=1.5) == (None, False)
    finally:
        close()
        history.close()
        if server:
            server.shutdown()
            server.server_close()
            os.close(server.owner)


def test_relay_history_rejects_pre_reset_time_and_releases_compressed_bytes():
    instance = still_source.RelayHistory()
    initial = still_source.RelayHistory.total
    instance.add(b"header", 0., .1, b"old", 100.1)
    assert instance.read(100.01)
    instance.add(b"header", 10., 10.1, b"next", 133.1)
    try:
        assert instance.read(100.01) is None
        assert instance.read(133.01).data == b"headernext"
        assert still_source.RelayHistory.total == initial + 4
    finally:
        instance.close()
    assert still_source.RelayHistory.total == initial


@pytest.mark.skipif(sys.platform != "linux", reason="Recorder production IPC is a private Linux socket")
def test_toggle_stills_on_a_running_relay_without_replacing_its_input_or_live_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(still_source, "_server", None)
    root = tmp_path / ".ai-events"
    url = "rtsp://192.0.2.1/fixture"
    relay = RecorderRelay.open(root, 9, "sub", url, "tcp")
    assert relay is not None
    try:
        endpoints = relay.reader, relay.writer, relay.path.stat().st_ino
        assert relay.history is None and still_source._server is None
        relay.set_still(True)
        server = still_source._server
        keys = {"sub": still_source.source_key(9, "sub", url, "tcp")}
        assert server.lookup(9, time.time(), keys, after=False) == (None, True)
        os.write(relay.writer, _wire())
        deadline = time.monotonic() + 2
        while not relay.history.parts and time.monotonic() < deadline:
            time.sleep(.02)
        assert relay.history.parts
        relay.set_still(False)
        assert relay.history is None and server.lookup(9, time.time(), keys, after=False) == (None, False)
        relay.set_still(True)
        assert server.lookup(9, time.time(), keys, after=False) == (None, True)
        assert (relay.reader, relay.writer, relay.path.stat().st_ino) == endpoints
    finally:
        relay.abort()
        deadline = time.monotonic() + 2
        while relay.path.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        if (server := still_source._server) is not None:
            server.shutdown()
            server.server_close()
            os.close(server.owner)


def test_toggle_stills_for_existing_preroll_never_changes_feed_process(monkeypatch):
    from recorder_core import event_buffer

    events = []
    def register(*args):
        events.append("register")
        return lambda: events.append("unregister")

    monkeypatch.setattr(event_buffer, "register", register)
    feed = Feed(PacketBudget(), 7, "rtsp://192.0.2.1/fixture", "tcp", "main", 30)
    process = feed.proc = object()
    feed.still_ready = True
    feed.set_still(True)
    feed.set_still(True)
    feed.set_still(False)
    assert events == ["register", "unregister"]
    assert feed.proc is process


def test_existing_preroll_exports_the_trigger_frame_using_the_shipping_pyav():
    av = pytest.importorskip("av")
    feed = Feed(PacketBudget(), 7, None, "tcp", "sub", 30)
    with av.open(BytesIO(_wire()), format="matroska") as demuxer:
        stream = demuxer.streams.video[0]
        feed.streams = {stream.index: stream}
        epoch = 1_800_000_000.
        for index, packet in enumerate(demuxer.demux(stream), 1):
            if packet.pts is None or not packet.size:
                continue
            point = epoch + float(packet.pts * packet.time_base)
            at_decode = None if packet.dts is None else epoch + float(packet.dts * packet.time_base)
            sample = Sample(index, packet, point, .1, True, packet.is_keyframe, at_decode)
            feed.pool.append(feed, sample)
            feed.latest_at = max(feed.latest_at or point, point + .1)
        window = feed.still_window(epoch + 2.5)
        assert window is not None
        image = frames._from_recorder(window, frames.utc_now() + timedelta(seconds=4))
        rgb = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "mjpeg", "-i", "pipe:0",
                              "-vf", "scale=1:1", "-threads", "1", "-pix_fmt", "rgb24",
                              "-frames:v", "1", "-f", "rawvideo", "pipe:1"],
                             input=image, capture_output=True, check=True, timeout=5).stdout
        assert len(rgb) == 3 and rgb[1] > 170 and rgb[0] < 50 and rgb[2] < 50


def test_same_forward_limit_in_preroll_and_archive_across_missing_packets(tmp_path):
    av = pytest.importorskip("av")
    assert still_source.MATCH_SECONDS == frames.MATCH_SECONDS == .600
    assert frames.FIRST_PUSH_SECONDS == 2
    epoch = 1_800_000_000.
    feed = Feed(PacketBudget(), 7, None, "tcp", "main", 30)
    path = tmp_path / "packet-gap.mkv"
    # 900 ms red, then a gap until the first green keyframe at 2000 ms.
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=red:s=128x72:r=10:d=2",
        "-f", "lavfi", "-i", "color=lime:s=128x72:r=10:d=2",
        "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0,select=not(between(t\\,1\\,1.99))[out]",
        "-map", "[out]", "-fps_mode", "vfr", "-threads", "1", "-g", "10", "-bf", "0",
        "-c:v", "libx264", str(path)], timeout=10, check=True)
    with av.open(str(path)) as demuxer:
        stream = demuxer.streams.video[0]
        feed.streams = {stream.index: stream}
        for index, packet in enumerate(demuxer.demux(stream), 1):
            if packet.pts is not None and packet.size:
                point = epoch + float(packet.pts * packet.time_base)
                feed.pool.append(feed, Sample(index, packet, point, .1, True, packet.is_keyframe, point))
        for delay in (.578328, .600, .601, .9):
            offset = 2 - delay
            deadline = frames.utc_now() + timedelta(seconds=3)
            window = feed.still_window(epoch + offset)
            archive = frames._from_timed_file(path, offset, deadline)
            if delay > .600:
                assert window is None and not archive
                continue
            assert window and window.upper == pytest.approx(.600 - delay, abs=1e-6)
            for frame in (frames._from_recorder(window, deadline), archive):
                red, green, blue = _pixel(frame)
                assert green > 170 and red < 50 and blue < 50


def test_last_packet_duration_does_not_invent_a_future_frame():
    # The Panorama failure: 960 ms PTS + 40 ms nominal duration, target 998.4 ms.
    av = pytest.importorskip("av")
    epoch = 1_800_000_000.
    feed = Feed(PacketBudget(), 7, None, "tcp", "main", 30)
    raw = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi",
        "-i", "color=lime:s=128x72:r=25:d=2", "-c:v", "libx264", "-threads", "1",
        "-g", "25", "-bf", "0", "-f", "matroska", "pipe:1"], timeout=8)
    with av.open(BytesIO(raw), format="matroska") as demuxer:
        stream = demuxer.streams.video[0]
        feed.streams = {stream.index: stream}
        goal = epoch + .9984
        for seq, packet in enumerate(demuxer.demux(stream), 1):
            if packet.pts is None or not packet.size:
                continue
            at = epoch + float(packet.pts * packet.time_base)
            feed.pool.append(feed, Sample(seq, packet, at, .04, True, packet.is_keyframe, at))
            if seq == 25:
                trace = {}
                assert feed.still_window(goal, trace=trace) is None
                assert trace["last_ms"] == -38
            if seq == 26:
                window = feed.still_window(goal)
                assert window is not None
                rgb = _pixel(frames._from_recorder(window, frames.utc_now() + timedelta(seconds=2)))
                assert rgb[1] > 170
                return
    pytest.fail("fixture must include the next keyframe")
