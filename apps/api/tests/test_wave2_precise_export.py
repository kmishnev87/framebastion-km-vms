from datetime import datetime, timedelta
from pathlib import Path
from array import array
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from app.services import archive_exports as exports


def test_export_write_budget_preserves_disk_reserve_and_mux_headroom(tmp_path, monkeypatch):
    reserve = exports.EXPORT_FREE_SPACE_RESERVE_BYTES
    overhead = exports.EXPORT_MUX_HEADROOM_BYTES
    free = reserve + overhead + 20_000
    monkeypatch.setattr(exports.shutil, "disk_usage", lambda _: SimpleNamespace(free=free))
    assert exports._export_write_budget(tmp_path) == 20_000
    free = reserve + overhead
    with pytest.raises(RuntimeError, match="insufficient_export_space"):
        exports._export_write_budget(tmp_path)


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="media tools unavailable")
def test_partial_export_never_reveals_the_previous_gop(tmp_path, monkeypatch):
    def run_media_tool(args, *, timeout, **_):
        return subprocess.run(args, timeout=timeout, text=True, capture_output=True, check=False)

    monkeypatch.setattr(exports, "_run_media_tool", run_media_tool)
    source_path = tmp_path / "source.mkv"
    target = tmp_path / "clip.mkv"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i",
        "color=red:s=64x64:r=25:d=2[r];color=blue:s=64x64:r=25:d=3[b];"
        "color=green:s=64x64:r=25:d=2[g];[r][b][g]concat=n=3:v=1:a=0",
        "-c:v", "libx264", "-g", "100", "-keyint_min", "100", "-sc_threshold", "0",
        str(source_path),
    ], timeout=30, check=True, capture_output=True)

    start = datetime(2026, 1, 1)
    source = SimpleNamespace(path=source_path, start_ts=start, end_ts=start + timedelta(seconds=7))
    job = SimpleNamespace(start_ts=start + timedelta(seconds=2), end_ts=start + timedelta(seconds=5))
    plan = [(0, job.start_ts, job.end_ts)]
    assert not exports._can_copy_whole_sources([source], plan)
    dimensions, audio = exports._probe_clip_inputs([source], limit_resolution=False)
    exports._normalize_event_clip_part(
        source, target, job.start_ts, job.end_ts, size=dimensions, has_audio=audio[source_path],
        fixed_fps=False, align_audio=False,
    )
    monkeypatch.setattr(exports, "_export_root", lambda: Path(tmp_path))
    exports._validate_output(job, target)
    raw = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(target),
        "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "rgb24", "-",
    ], timeout=30)
    frame_bytes = 64 * 64 * 3
    assert len(raw) == 75 * frame_bytes
    for offset in range(0, len(raw), frame_bytes):
        red, green, blue = raw[offset:offset + 3]
        assert blue > 210 and red < 30 and green < 30


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="media tools unavailable")
def test_precise_export_does_not_include_audio_from_outside_the_selection(tmp_path, monkeypatch):
    monkeypatch.setattr(exports, "_run_media_tool", lambda args, *, timeout, **_:
                        subprocess.run(args, timeout=timeout, text=True, capture_output=True, check=False))
    source_path = tmp_path / "source-audio.mkv"
    target = tmp_path / "clip-audio.mkv"
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
        "color=blue:s=64x64:r=25:d=6", "-f", "lavfi", "-i",
        r"aevalsrc=if(between(t\,2\,4)\,0\,0.7*sin(2*PI*660*t)):s=48000:d=6",
        "-c:v", "libx264", "-g", "100", "-c:a", "pcm_s16le", str(source_path),
    ], timeout=30, check=True, capture_output=True)
    start = datetime(2026, 1, 1)
    source = SimpleNamespace(path=source_path, start_ts=start, end_ts=start + timedelta(seconds=6))
    left, right = start + timedelta(seconds=2.05), start + timedelta(seconds=3.95)
    exports._normalize_event_clip_part(source, target, left, right, size=(64, 64),
                                       has_audio=True, fixed_fps=False, align_audio=False)
    raw = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(target),
        "-map", "0:a:0", "-f", "s16le", "-",
    ], timeout=30)
    samples = array("h", raw)
    assert 1.89 * 48000 <= len(samples) <= 1.95 * 48000
    assert max(map(abs, samples)) < 100
