"""Validate time mapping against the *finished* browser MP4, not planned cuts.

Portable renders use independently decodable chunks. Their measured
lengths predict the splice positions; the final file must have those keyframes
and exactly the resulting number of frames. No check decodes the whole export.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
import json
import math
from pathlib import Path


_MAX_SECONDS = 86405
_MAX_PARTS = 100_000  # The existing export queue's total source limit.
_READ_BATCH = 128


def _failure() -> RuntimeError:
    return RuntimeError("portable_timeline_validation_failed")


@dataclass(frozen=True)
class AudioClock:
    codec: str
    profile: str | None
    start: Fraction
    duration: Fraction
    sample_rate: int


@dataclass(frozen=True)
class VideoClock:
    tick: Fraction
    duration: Fraction
    frame_count: int
    frame_rate: Fraction
    width: int
    height: int
    playback_seconds: float
    audio: AudioClock | None = None


@dataclass(frozen=True)
class WallCut:
    start_utc: datetime
    end_utc: datetime
    video: VideoClock


def _probe(path: Path, args: list[str], run, *, all_streams: bool = False) -> dict:
    select = [] if all_streams else ["-select_streams", "v:0"]
    result = run(["ffprobe", "-v", "error", *select, *args, "-of", "json", str(path)],
                 timeout=30, read_paths=(path,))
    if result.returncode or result.stderr or not result.stdout or len(result.stdout) > 1024 * 1024:
        raise _failure()
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise _failure() from None
    if not isinstance(data, dict):
        raise _failure()
    return data


def probe_video_clock(path: Path, run) -> VideoClock:
    data = _probe(path, ["-show_entries", "stream=codec_type,codec_name,profile,sample_rate,pix_fmt,width,height,"
                                         "start_pts,duration_ts,time_base,nb_frames,avg_frame_rate:format=format_name,duration"],
                  run, all_streams=True)
    return parse_video_clock(data)


def parse_video_clock(data: dict) -> VideoClock:
    try:
        stream, = [item for item in data["streams"] if item["codec_type"] == "video"]
        audio_streams = [item for item in data["streams"] if item["codec_type"] == "audio"]
        if len(audio_streams) > 1:
            raise ValueError("unexpected audio tracks")
        info = data["format"]
        tick = Fraction(stream["time_base"])
        duration = int(stream["duration_ts"]) * tick
        frames = int(stream["nb_frames"])
        rate = Fraction(stream["avg_frame_rate"])
        width, height = int(stream["width"]), int(stream["height"])
        playback_seconds = float(info["duration"])
        audio = None
        if audio_streams:
            sound = audio_streams[0]
            sound_tick = Fraction(sound["time_base"])
            audio = AudioClock(sound["codec_name"], sound.get("profile"), int(sound["start_pts"]) * sound_tick,
                               int(sound["duration_ts"]) * sound_tick, int(sound["sample_rate"]))
            if audio.duration <= 0 or audio.sample_rate <= 0:
                raise ValueError("invalid audio clock")
        valid = ("mp4" in info["format_name"].split(",") and stream["codec_name"] == "h264" and stream["pix_fmt"] == "yuv420p"
                 and int(stream["start_pts"]) == 0 and 0 < tick <= Fraction(1, 1000)
                 and 0 < duration <= _MAX_SECONDS and 0 < frames and 0 < rate <= 120
                 and abs(duration - frames / rate) <= tick
                 and width > 0 and height > 0 and math.isfinite(playback_seconds)
                 and abs(playback_seconds - float(duration)) <= .15)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        raise _failure() from None
    if not valid:
        raise _failure()
    return VideoClock(tick, duration, frames, rate, width, height, playback_seconds, audio)


def can_copy_cut_boundaries(path: Path, boundaries: list[Fraction], run) -> bool:
    """Require exact, independently decodable cuts rather than allowing seek to snap."""
    if not boundaries:
        return True
    intervals = ",".join(f"{float(position) + .002:.6f}%+#1" for position in boundaries)
    try:
        data = _probe(path, ["-read_intervals", intervals, "-show_packets", "-show_entries",
                            "packet=pts,flags:stream=start_pts,time_base,has_b_frames:format=start_time"], run)
        video, = data["streams"]
        packets = data["packets"]
        tick = Fraction(video["time_base"])
        return (int(video["has_b_frames"]) == 0 and int(video["start_pts"]) == 0
                and Fraction(data["format"]["start_time"]) == 0 and len(packets) == len(boundaries)
                and all("K" in packet["flags"] and abs(int(packet["pts"]) * tick - expected) <= Fraction(1, 1_000_000)
                        for packet, expected in zip(packets, boundaries)))
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return False
    except RuntimeError as error:
        if str(error) != "portable_timeline_validation_failed":
            raise
        return False


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def verified_coverage(path: Path, cuts: list[WallCut], start_utc: datetime, end_utc: datetime, run) -> tuple[VideoClock, dict]:
    if not 1 <= len(cuts) <= _MAX_PARTS:
        raise _failure()
    start, end = _as_utc(start_utc), _as_utc(end_utc)
    if not 0 < (end - start).total_seconds() <= 86400:
        raise _failure()
    final = probe_video_clock(path, run)
    positions, boundaries = [], []
    previous, expected, frames = start, Fraction(0), 0
    for cut in cuts:
        left, right = _as_utc(cut.start_utc), _as_utc(cut.end_utc)
        video = cut.video
        span = (right - left).total_seconds()
        if (left < previous or right > end or span <= 0
                or (video.width, video.height) != (final.width, final.height)
                or abs(float(video.duration) - span) > 1.0 / float(video.frame_rate) + .002):
            raise _failure()
        positions.append(expected)
        boundaries.append((left, right))
        previous, expected, frames = right, expected + video.duration, frames + video.frame_count
    if frames != final.frame_count or abs(final.duration - expected) > final.tick:
        raise _failure()

    # Seek slightly after each expected boundary so ffprobe can seek back to
    # the exact keyframe, including when a rational frame period is rounded to
    # microseconds. One packet per cut, rather than a scan of all video frames.
    observed = []
    for offset in range(0, len(positions), _READ_BATCH):
        batch = positions[offset:offset + _READ_BATCH]
        intervals = ",".join(f"{float(position) + .002:.6f}%+#1" for position in batch)
        packets = _probe(path, ["-read_intervals", intervals, "-show_packets", "-show_entries", "packet=pts,flags"], run).get("packets", [])
        if not isinstance(packets, list) or len(packets) != len(batch):
            raise _failure()
        try:
            for wanted, packet in zip(batch, packets):
                actual = int(packet["pts"]) * final.tick
                if "K" not in packet["flags"] or abs(actual - wanted) > final.tick:
                    raise _failure()
                observed.append(actual)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise _failure() from None

    recorded, episodes, gaps = 0.0, [], []
    previous = start
    for (left, right), lo, hi in zip(boundaries, observed, [*observed[1:], final.duration]):
        if hi <= lo:
            raise _failure()
        if left > previous:
            gaps.append({"start_utc": _stamp(previous), "end_utc": _stamp(left)})
        episodes.append({"start_utc": _stamp(left), "end_utc": _stamp(right),
                         "output_start_seconds": float(lo), "output_end_seconds": float(hi)})
        recorded += (right - left).total_seconds()
        previous = right
    if previous < end:
        gaps.append({"start_utc": _stamp(previous), "end_utc": _stamp(end)})
    return final, {"episodes": episodes, "gaps": gaps, "recorded_seconds": recorded}
