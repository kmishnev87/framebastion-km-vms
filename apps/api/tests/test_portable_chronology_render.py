from datetime import datetime, timedelta
import json
import subprocess
from types import SimpleNamespace

import pytest

from app.services import archive_exports as exports
from app.services.portable_chronology import render


BASE = datetime(2026, 1, 1, 12)


def make_video(path, *, seconds=2, rate=10, size="96x64", video="libx264", audio=None, bframes=0):
    args = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}"]
    if audio:
        args += ["-f", "lavfi", "-i", "sine=frequency=480:sample_rate=48000", "-c:a", audio]
    args += ["-t", str(seconds), "-c:v", video, "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-threads", "1",
             "-g", str(rate), "-bf", str(bframes)]
    if video == "libx264":
        args += ["-sc_threshold", "0"]
    else:
        args += ["-x265-params", "pools=none:frame-threads=1:log-level=error"]
    subprocess.run([*args, str(path)], check=True, timeout=30)
    return path


def cut(path, start, end):
    return SimpleNamespace(path=path, start_ts=BASE + timedelta(seconds=start), end_ts=BASE + timedelta(seconds=end))


def ffprobe(path):
    # Inspect the actual artifact, and keep the codec / frame count assertions
    # independent of what the renderer claims to have selected.
    payload = subprocess.check_output(["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)], timeout=15)
    return {item["codec_type"]: item for item in json.loads(payload)["streams"]}


def decoded_hashes(path):
    data = subprocess.check_output(["ffmpeg", "-v", "error", "-i", str(path), "-an", "-c:v", "rawvideo", "-threads", "1",
                                    "-f", "framemd5", "-"], timeout=15, text=True)
    return [line.rsplit(",", 1)[-1].strip() for line in data.splitlines() if not line.startswith("#")]


def audio_packet_hashes(path):
    payload = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets", "-show_data_hash", "sha256",
                                       "-show_entries", "packet=data_hash", "-of", "json", str(path)], timeout=15)
    return [packet["data_hash"] for packet in json.loads(payload)["packets"]]


@pytest.fixture
def make_export(tmp_path, monkeypatch):
    # The queue's separate tests exercise real archive identity revalidation.
    monkeypatch.setattr(exports, "_assert_sources_unchanged", lambda _: None)
    monkeypatch.setattr(exports, "_export_write_budget", lambda _: 256 * 1024**2)
    original = exports._run_media_tool
    calls = []

    def observe(args, **kwargs):
        if args[0] == "ffmpeg":
            calls.append(tuple(args))
        return original(args, **kwargs)

    monkeypatch.setattr(exports, "_run_media_tool", observe)

    def run(sources, *, start=0, end=4):
        job = SimpleNamespace(start_ts=BASE + timedelta(seconds=start), end_ts=BASE + timedelta(seconds=end))
        directory = tmp_path / "render"
        directory.mkdir()
        return render.render_portable_camera(job, sources, directory, tmp_path), calls

    return run


@pytest.mark.parametrize("ext,rate", [("mp4",15), ("mkv",25), ("mkv",15)])
def test_whole_batch_identity_and_fallback(tmp_path, make_export, ext, rate):
    sources = [cut(make_video(tmp_path / f"clip '{i}.{ext}", rate=rate), 4*i, 4*i+2) for i in range(4)]
    expected = [digest for item in sources for digest in decoded_hashes(item.path)]
    (output, _, _, checksum, coverage), calls = make_export(sources, end=16)
    assert all(item.path.is_file() for item in sources)
    assert decoded_hashes(output) == expected
    assert checksum == exports._sha256(output)
    assert len(coverage["episodes"]) == 4
    assert len(calls) == (5 if ext == "mkv" and rate == 15 else 1)


def test_compatible_mkv_copies_video_with_exact_decoded_frames_and_wall_gap(tmp_path, make_export):
    first = make_video(tmp_path / "first.mkv", rate=15)
    second = make_video(tmp_path / "later.mkv", rate=15)
    (output, _, _, _, coverage), calls = make_export([cut(first, 0, 2), cut(second, 9, 11)], end=12)
    assert not any("libx264" in args for args in calls)
    assert decoded_hashes(output) == decoded_hashes(first) + decoded_hashes(second)
    video = ffprobe(output)["video"]
    assert (video["codec_name"], video["width"], video["height"], video["r_frame_rate"]) == ("h264", 96, 64, "15/1")
    assert coverage["episodes"][1]["output_start_seconds"] == pytest.approx(2, abs=.002)
    assert coverage["gaps"][0] == {"start_utc": "2026-01-01T12:00:02Z", "end_utc": "2026-01-01T12:00:09Z"}


def test_compatible_aac_is_not_encoded_again(tmp_path, make_export):
    path = make_video(tmp_path / "original.mp4", audio="aac", rate=15)
    (output, _, _, _, _), calls = make_export([cut(path, 0, 2)])
    assert calls and not any("libx264" in args or "pcm_s16le" in args or "-b:a" in args for args in calls)
    assert ffprobe(output)["audio"]["codec_name"] == "aac"
    assert decoded_hashes(output) == decoded_hashes(path)
    assert audio_packet_hashes(output) == audio_packet_hashes(path)


def test_incompatible_audio_is_converted_without_touching_video(tmp_path, make_export):
    path = make_video(tmp_path / "audio.mkv", audio="pcm_s16le", rate=20)
    (output, _, _, _, _), calls = make_export([cut(path, 0, 2)])
    assert any("128k" in args for args in calls)
    assert not any("libx264" in args for args in calls)
    assert ffprobe(output)["audio"]["codec_name"] == "aac"
    assert ffprobe(output)["audio"]["channels"] == 1
    assert decoded_hashes(output) == decoded_hashes(path)


def test_clean_keyframe_cut_copies_only_selected_frames(tmp_path, make_export):
    path = make_video(tmp_path / "original.mkv", seconds=4)
    (output, _, _, _, coverage), calls = make_export([cut(path, 0, 4)], start=1, end=3)
    assert not any("libx264" in args for args in calls)
    assert decoded_hashes(output) == decoded_hashes(path)[10:30]
    assert coverage["episodes"][0]["start_utc"] == "2026-01-01T12:00:01Z"


def test_non_keyframe_cut_is_precise_and_keeps_native_frame_rate(tmp_path, make_export):
    path = make_video(tmp_path / "original.mkv", seconds=4, rate=20)
    (output, _, duration, _, coverage), calls = make_export([cut(path, 0, 4)], start=.35, end=2.65)
    encodes = [args for args in calls if "libx264" in args]
    assert len(encodes) == 1 and encodes[0][encodes[0].index("-crf") + 1] == "16"
    assert "-maxrate" not in encodes[0] and "-b:v" not in encodes[0]
    assert ffprobe(output)["video"]["r_frame_rate"] == "20/1"
    assert duration == pytest.approx(2.30, abs=.051)
    assert coverage["episodes"][0]["start_utc"] == "2026-01-01T12:00:00.350000Z"


def test_hevc_conversion_has_no_1080p_or_25fps_clamp(tmp_path, make_export):
    path = make_video(tmp_path / "hevc.mkv", seconds=.6, size="1920x1200", video="libx265", rate=15)
    (output, _, _, _, _), calls = make_export([cut(path, 0, .6)])
    assert sum("libx264" in args for args in calls) == 1
    video = ffprobe(output)["video"]
    assert (video["codec_name"], video["width"], video["height"], video["r_frame_rate"]) == ("h264", 1920, 1200, "15/1")


def test_changed_camera_resolution_is_padded_not_downscaled(tmp_path, make_export):
    first = make_video(tmp_path / "wide.mkv", size="160x72", rate=15)
    next_source = make_video(tmp_path / "taller.mkv", size="128x96", rate=15)
    (output, _, _, _, _), calls = make_export([cut(first, 0, 2), cut(next_source, 2, 4)])
    encodes = [args[args.index("-vf") + 1] for args in calls if "libx264" in args]
    assert len(encodes) == 2 and all("pad=160:96" in filters and "scale=" not in filters for filters in encodes)
    video = ffprobe(output)["video"]
    assert (video["width"], video["height"], video["r_frame_rate"]) == (160, 96, "15/1")


def test_native_average_rate_is_used_when_container_rate_cannot_be_used(tmp_path):
    info = exports.ExportClipInput(2.0, (1920, 1200), (), None, "1000/1", average_frame_rate="60000/1001")
    size, chosen_rate, scale, _ = render._encode_geometry({tmp_path / "probe.mkv": info})
    assert size == (1920, 1200) and str(chosen_rate) == "60000/1001" and scale % 60_000 == 0
