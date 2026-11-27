"""Exercise real FFmpeg and the private Linux socket with a synthetic camera feed."""
from contextlib import suppress
import shutil
import subprocess
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace

import pytest

from app.services.live_engine import stream_instance as live
from app.services.live_engine.ffmpeg import ProbeResult, build_hls_command, probe_video_codec
from app.services.live_engine.recorder_ingress import RecorderIngress
from app.services.media_process import media_process as live_media
from recorder_core.live_relay import RecorderRelay
from recorder_core.media_process import media_command as capture_media


URL = "rtsp://test.invalid/synthetic/main"


def camera(**kwargs):
    return SimpleNamespace(**{"id": 7, "name": "test", "rtsp_main_url": URL,
                              "rtsp_sub_url": "rtsp://test.invalid/sub", "rtsp_transport": "tcp", **kwargs})


def wait_until(call, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        value = call()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("condition was not reached")


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", *map(str, args)],
                   check=True, timeout=15, capture_output=True)


def archive_video_hash(path):
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-f", "framemd5", "pipe:1"],
        timeout=10,
    )


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("ffmpeg"), reason="Linux media and Unix sockets")
def test_real_media_tap_preserves_archive_audio_and_video_and_loses_no_writer_on_stop():
    with tempfile.TemporaryDirectory(prefix="km-relay-") as directory:
        root = Path(directory)
        archive = root / "archive"
        archive.mkdir()
        source = root / "source.mkv"
        ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=15:duration=7",
               "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000:duration=7",
               "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=44100:duration=7",
               "-map", "0:v:0", "-map", "1:a:0", "-map", "2:a:0", "-c:v", "libx264",
               "-threads:v", "1", "-bf", "0", "-g", "15", "-c:a:0", "pcm_alaw", "-c:a:1", "aac", source)
        reference = archive / "reference.mp4"
        recorded = archive / "recorded.mp4"
        output = ["-map", "0:v:0", "-map", "0:a?", "-c:v", "copy", "-c:a", "aac"]
        ffmpeg("-i", source, *output, reference)
        relay = RecorderRelay.open(root / ".ai-events", 7, "main", URL, "tcp")
        assert relay is not None
        assert RecorderRelay.open(root / ".ai-events", 7, "main", URL, "tcp") is None
        original = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-re", "-i", str(source), *output, str(recorded)]
        command = relay.args(original)
        assert command[:len(original)] == original and command.count("-i") == 1
        argv, environment = capture_media(command, read_paths=(source,), output_dir=archive)
        writer = subprocess.Popen(argv, env=environment, **relay.popen_options(), stderr=subprocess.PIPE)
        relay.done_spawning()
        stalled = hls = None
        try:
            ingress = RecorderIngress.candidate(root, camera(), "main", URL)
            assert ingress
            assert RecorderIngress.candidate(root, camera(), "sub", URL) is None
            def try_connect():
                with suppress(OSError):
                    return ingress.connect()
            stalled = wait_until(try_connect)
            wrong = RecorderIngress.candidate(root, camera(rtsp_transport="udp"), "main", URL)
            with pytest.raises(OSError, match="does not match"):
                wrong.connect()
            changed_url = URL + "?different"
            different = RecorderIngress.candidate(root, camera(rtsp_main_url=changed_url), "main", changed_url)
            with pytest.raises(OSError, match="does not match"):
                different.connect()
            probe = probe_video_codec(URL, "tcp", recorder_ingress=ingress)
            assert (probe.codec, probe.width, probe.height, probe.audio_codec, probe.audio_sample_rate) == (
                "h264", 640, 360, "pcm_alaw", 8000,
            ), probe
            hls_dir = root / "live"
            hls_dir.mkdir()
            cmd = build_hls_command(camera=camera(), stream="main", input_url=URL, out_dir=hls_dir,
                                    mode="copy", recorder_input=True)
            assert URL not in cmd
            argv, options = live_media(cmd, output_dir=hls_dir)
            with ingress.connect() as client:
                hls = subprocess.Popen(argv, **options, stdin=client, stderr=subprocess.DEVNULL)
            wait_until(lambda: (hls_dir / "index.m3u8").exists())
            assert writer.poll() is None
            # Neither a non-reading peer nor losing the entire optional tap can
            # cause the independent archive output to end early.
            relay.abort()
            wait_until(lambda: not relay.path.exists())
            assert writer.poll() is None
            _, stderr = writer.communicate(timeout=12)
            assert writer.returncode == 0, stderr
            assert archive_video_hash(reference) == archive_video_hash(recorded)
            assert subprocess.check_output(
                ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
                 "stream=codec_name,sample_rate", "-of", "csv=p=0", str(recorded)], timeout=5
            ).splitlines() == [b"aac,8000", b"aac,44100"]
        finally:
            if stalled:
                stalled.close()
            for process in (hls, writer):
                if process is not None and process.poll() is None:
                    process.kill()
                    process.wait(timeout=5)
            relay.abort()


def test_hls_probes_real_camera_if_relay_is_incompatible(monkeypatch):
    tile = live.StreamInstance(7, "main")
    broken = object()
    calls = []
    monkeypatch.setattr(RecorderIngress, "candidate", lambda *ignored: broken)
    def probe(url, transport, **options):
        calls.append((url, transport, options.get("recorder_ingress")))
        if options:
            return ProbeResult(codec=None, safe_for_copy=False, error="local tap unavailable")
        return ProbeResult(codec="h264", safe_for_copy=True, width=640, height=360, fps=15)
    monkeypatch.setattr(live, "probe_video_codec", probe)
    tile._choose_mode(camera(), URL)
    assert calls == [(URL, "tcp", broken), (URL, "tcp", None)]
    assert tile.recorder_ingress is None
    tile._choose_mode(camera(), URL)
    assert calls[-1] == (URL, "tcp", None) and len(calls) == 3
