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
from recorder_core.event_buffer import Feed, PacketBudget, Sample


def _wire():
    return subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "color=red:s=128x72:r=10:d=2",
        "-f", "lavfi", "-i", "color=lime:s=128x72:r=10:d=2",
        "-f", "lavfi", "-i", "color=blue:s=128x72:r=10:d=2",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]", "-map", "[v]",
        "-c:v", "libx264", "-threads", "1", "-g", "30",
        "-live", "1", "-cluster_time_limit", "250", "-f", "matroska", "pipe:1",
    ], timeout=15)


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
