import json
from subprocess import CompletedProcess, TimeoutExpired

import pytest

from app.services.live_engine import ffmpeg


URL = "rtsp://camera.invalid/fixture"


@pytest.mark.parametrize("with_audio", [False, True])
def test_probes_first_video_and_audio_in_one_invocation(monkeypatch, with_audio):
    video = dict(index=1, codec_type="video", codec_name="h264", width=1920, height=1080,
                 avg_frame_rate="0/0", r_frame_rate="30000/1001")
    secondary_video = dict(index=4, codec_type="video", codec_name="mjpeg")
    first_audio = dict(index=2, codec_type="audio", codec_name="pcm_alaw", channels=1, sample_rate="8000")
    extra_audio = dict(index=3, codec_type="audio", codec_name="aac")
    calls = []

    def command(args, ingress):
        calls.append((args, ingress))
        streams = [secondary_video, video, extra_audio, first_audio] if with_audio else [secondary_video, video]
        return CompletedProcess(args, 0, stdout=json.dumps({"streams": streams}), stderr="")

    monkeypatch.setattr(ffmpeg, "_probe_command", command)
    result = ffmpeg.probe_video_codec(URL, "udp")
    assert result == ffmpeg.ProbeResult(
        "h264", True, width=1920, height=1080, fps=29.970,
        audio_codec="pcm_alaw" if with_audio else None,
        audio_channels=1 if with_audio else None, audio_sample_rate=8000 if with_audio else None,
    )
    assert len(calls) == 1
    command, ingress = calls[0]
    assert command[-1] == URL and "-select_streams" not in command
    assert command[command.index("-rtsp_transport") + 1] == "udp" and ingress is None


def test_incomplete_combined_response_uses_separate_compatible_probes(monkeypatch):
    calls = []

    def command(args, ingress):
        calls.append(args)
        if "-select_streams" not in args:
            return CompletedProcess(args, 0, stdout='{"streams":"legacy"}', stderr="")
        selection = args[args.index("-select_streams") + 1]
        values = ("codec_name=hevc\nwidth=3840\nheight=2160\navg_frame_rate=25/1\n" if selection == "v:0"
                  else "codec_name=aac\nchannels=2\nsample_rate=44100\n")
        return CompletedProcess(args, 0, stdout=values, stderr="")

    monkeypatch.setattr(ffmpeg, "_probe_command", command)
    assert ffmpeg.probe_video_codec(URL, "tcp") == ffmpeg.ProbeResult(
        "hevc", False, width=3840, height=2160, fps=25,
        audio_codec="aac", audio_channels=2, audio_sample_rate=44100,
    )
    assert len(calls) == 3


@pytest.mark.parametrize("failure", ["timeout", "401 Unauthorized", "Connection refused"])
def test_offline_or_rejected_camera_is_not_probed_again(monkeypatch, failure):
    calls = []

    def command(args, ingress):
        calls.append(args)
        if failure == "timeout":
            raise TimeoutExpired(args, 8)
        return CompletedProcess(args, 1, stdout="", stderr=f"{URL}: {failure}")

    monkeypatch.setattr(ffmpeg, "_probe_command", command)
    result = ffmpeg.probe_video_codec(URL, "tcp")
    assert len(calls) == 1 and "rtsp://" not in result.error
    if failure != "timeout":
        assert failure in result.error
