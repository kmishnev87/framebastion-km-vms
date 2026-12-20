"""Build browser-compatible MP4s, copying safe tracks before encoding anything."""
from __future__ import annotations

from fractions import Fraction
import math
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from app.services import archive_exports as exports
from app.services.portable_chronology.media_index import (
    WallCut, VideoClock, can_copy_cut_boundaries, parse_video_clock, probe_video_clock, verified_coverage,
)


_BASE_TIMESCALE = 90_000
_VIDEO_CRF = 16  # Quality target, no output bitrate or resolution cap.
_AAC_LAYOUTS = {1: "mono", 2: "stereo", 3: "3.0", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
_FALLBACK_ERRORS = {"portable_timeline_validation_failed", "incompatible_segments", "portable_audio_copy_unaligned"}


def _video_info(item):
    return dict(zip((*exports._TRACK_FIELDS, *exports._VIDEO_FIELDS), item.video))


def _audio_info(item):
    return dict(zip((*exports._TRACK_FIELDS, *exports._AUDIO_FIELDS), item.audio or ()))


def _seconds(delta) -> Fraction:
    # timedelta stores microseconds; don't compare approximate floats to video timestamps.
    return Fraction(delta.days * 86400 + delta.seconds) + Fraction(delta.microseconds, 1_000_000)


def _is_whole(source, start, end):
    return start == source.start_ts and end == source.end_ts


def _copyable_video(sources, plan, inputs):
    reference = inputs[sources[plan[0][0]].path]
    info = _video_info(reference)
    if not (info["codec_name"] == "h264" and info["pix_fmt"] == "yuv420p" and info["extradata_hash"]
            and info["field_order"] in (None, "unknown", "progressive")):
        return False
    if any(item.video != reference.video for item in inputs.values()):
        return False
    for index, start, end in plan:
        source = sources[index]
        boundaries = ([_seconds(start - source.start_ts)] if start != source.start_ts else [])
        if end != source.end_ts:
            boundaries.append(_seconds(end - source.start_ts))
        if boundaries:
            try:
                if not can_copy_cut_boundaries(source.path, boundaries, exports._run_media_tool):
                    return False
            except subprocess.TimeoutExpired:
                return False  # Optional fast-path proof, not required for accurate encoding.
    return True


def _copyable_audio(sources, plan, inputs):
    reference = inputs[sources[plan[0][0]].path]
    info = _audio_info(reference)
    return (info.get("codec_name") == "aac" and info.get("profile") == "LC" and bool(info.get("extradata_hash"))
            and all(item.audio == reference.audio for item in inputs.values())
            and all(_is_whole(sources[index], start, end) for index, start, end in plan))


def _even(value):
    return 2 * math.ceil(value / 2)


def _display_size(item):
    width, height = item.size
    try:
        ratio = Fraction((_video_info(item).get("sample_aspect_ratio") or "1:1").replace(":", "/"))
    except (ValueError, ZeroDivisionError):
        ratio = Fraction(1)
    if ratio > 1:
        width = math.ceil(width * ratio)
    elif 0 < ratio < 1:
        height = math.ceil(height / ratio)
    return width, height


def _encode_geometry(inputs):
    rates = []
    for item in inputs.values():
        for value in (item.frame_rate, item.average_frame_rate):
            try:
                candidate = Fraction(value).limit_denominator(1001)
            except (TypeError, ValueError, ZeroDivisionError):
                continue
            if 0 < candidate <= 120:
                rates.append(candidate)
                break
    if not rates:
        raise RuntimeError("incompatible_segments")
    rate = max(rates)
    shapes = {path: _display_size(item) for path, item in inputs.items()}
    width = _even(max(shape[0] for shape in shapes.values()))
    height = _even(max(shape[1] for shape in shapes.values()))
    # Exact periods for 29.97/59.94 as well as integer rates.
    ticks = rate.numerator
    timescale = ticks * max(1, math.ceil(_BASE_TIMESCALE / ticks))
    return (width, height), rate, timescale, shapes


def _require_audio_copy_clock(video):
    audio = video.audio
    if (not audio or audio.codec != "aac" or audio.profile != "LC" or audio.start != 0
            or abs(audio.duration - video.duration) > Fraction(1024, audio.sample_rate) + video.tick):
        raise RuntimeError("portable_audio_copy_unaligned")


def _check_mux(result, target, budget):
    exports._check_written_media(result, target, budget)
    # FFmpeg can silently shift timestamps while stream-copying a bad splice.
    diagnostic = (result.stderr or "").lower()
    if "non-monoton" in diagnostic or "non monoton" in diagnostic or "out of order" in diagnostic:
        raise RuntimeError("incompatible_segments")


def _render_cut(source, start, end, item, target, root, *, geometry, audio_mode, channels, timescale, final):
    offset = _seconds(start - source.start_ts)
    seconds = float(_seconds(end - start))
    copy_video = geometry is None
    budget = exports._export_write_budget(root)
    command = ["ffmpeg", "-v", "warning", "-xerror", "-y", "-filter_threads", "1", "-threads", "2"]
    if offset:
        command += ["-ss", f"{float(offset):.6f}"]
    command += ["-i", str(source.path)]
    if audio_mode == "normalize" and item.audio is None:
        command += ["-f", "lavfi", "-i", f"anullsrc=sample_rate=48000:channel_layout={_AAC_LAYOUTS[channels]}"]
    if not copy_video or not _is_whole(source, start, end):
        command += ["-t", f"{seconds:.6f}"]
    command += ["-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1"]
    if copy_video:
        command += ["-c:v", "copy"]
    else:
        (width, height), rate, _, shapes = geometry
        rendered_width, rendered_height = shapes[source.path]
        filters = []
        if (rendered_width, rendered_height) != item.size:
            filters.append(f"scale={rendered_width}:{rendered_height}")
        if (width, height) != (rendered_width, rendered_height):
            filters.append(f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2")
        filters.extend(("setsar=1", f"fps={rate}:start_time=0", "format=yuv420p"))
        command += ["-vf", ",".join(filters), "-c:v", "libx264", "-crf", str(_VIDEO_CRF), "-preset", "fast", "-threads", "2", "-bf", "0"]
    command += ["-video_track_timescale", str(timescale)]
    if audio_mode == "copy":
        command += ["-map", "0:a:0", "-c:a", "copy"]
    elif audio_mode == "normalize":
        # PCM keeps timing across chunks. AAC is encoded only once at the final mux.
        command += ["-map", "0:a:0" if item.audio is not None else "1:a:0",
                    "-c:a", "aac" if final else "pcm_s16le", "-ar", "48000", "-ac", str(channels),
                    "-af", f"aresample=48000:async=1:first_pts=0,apad,atrim=duration={seconds:.6f}"]
        if final:
            command += ["-b:a", f"{128 * channels}k"]
    if final:
        command += ["-movflags", "+faststart"]
    command += [*exports._mux_size_option(budget), str(target)]
    result = exports._run_media_tool(command, timeout=max(exports.GENERATION_TIMEOUT_SECONDS, math.ceil(seconds * 8 + 30)),
                                     read_paths=(source.path,), output_file=target, output_budget=budget)
    _check_mux(result, target, budget)


def _merge_window(parts, target, playlist, root, *, audio_mode, channels, timescale, final, originals=False):
    # Round cumulative positions, not individual clip lengths: hours of rational
    # frame durations must not accumulate the concat demuxer's microsecond rounding.
    lines = ["ffconcat version 1.0"]
    seconds, previous_us = Fraction(0), 0
    for path, duration in parts:
        seconds += duration
        end_us = round(seconds * 1_000_000)
        name = path.name
        if originals:
            if not path.is_absolute() or any(ch in str(path) for ch in "\r\n"):
                raise RuntimeError("incompatible_segments")
            name = "'" + str(path).replace("'", "'\\''") + "'"
        lines.append(f"file {name}\nduration {(end_us - previous_us) / 1_000_000:.6f}")
        previous_us = end_us
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    budget = exports._export_write_budget(root) - len(payload)
    if budget <= 0:
        raise RuntimeError("insufficient_export_space")
    playlist.write_bytes(payload)
    command = ["ffmpeg", "-v", "warning", "-xerror", "-y", "-filter_threads", "1", "-threads", "2",
               "-f", "concat", "-safe", "0" if originals else "1", "-protocol_whitelist", "file", "-i", str(playlist), "-map", "0:v:0",
               "-map_metadata", "-1", "-map_chapters", "-1", "-c:v", "copy", "-video_track_timescale", str(timescale)]
    if audio_mode == "copy":
        command += ["-map", "0:a:0", "-c:a", "copy"]
    elif audio_mode == "normalize":
        command += ["-map", "0:a:0", "-c:a", "aac" if final else "pcm_s16le", "-ar", "48000", "-ac", str(channels),
                    "-af", f"aresample=48000:async=1:first_pts=0,apad,atrim=duration={float(seconds):.6f}"]
        if final:
            command += ["-b:a", f"{128 * channels}k"]
    if final:
        command += ["-movflags", "+faststart"]
    command += [*exports._mux_size_option(budget), str(target)]
    result = exports._run_media_tool(command, timeout=exports._copy_timeout(sum(path.stat().st_size for path, _ in parts)),
                                     read_paths=(playlist, *(path for path, _ in parts)), output_file=target, output_budget=budget)
    _check_mux(result, target, budget)
    if not originals:
        for path, _ in parts:
            if path.parent != playlist.parent:
                raise RuntimeError("incompatible_segments")
            path.unlink()
    return target, seconds


def _render_attempt(job, sources, plan, inputs, directory, root, *, geometry, audio_mode, channels):
    timescale = geometry[2] if geometry else _BASE_TIMESCALE
    playlist = directory / "portable-concat.txt"
    output = directory / "result.mp4"
    single = len(plan) == 1
    cuts: list[WallCut] = []
    chunks: list[tuple[Path, Fraction]] = []
    window: list[tuple[Path, Fraction]] = []

    for i, (index, start, end) in enumerate(plan):
        exports._render_checkpoint(5 + int(i * 76 / len(plan)))
        source = sources[index]
        target = output if single else directory / f"cut-{i:06d}.mov"
        _render_cut(source, start, end, inputs[source.path], target, root, geometry=geometry,
                    audio_mode=audio_mode, channels=channels, timescale=timescale, final=single)
        clock = probe_video_clock(target, exports._run_media_tool)
        if audio_mode == "copy":
            _require_audio_copy_clock(clock)
        cuts.append(WallCut(start, end, clock))
        window.append((target, clock.duration))
        if len(window) == exports.EXPORT_RENDER_BATCH and i + 1 < len(plan):
            chunks.append(_merge_window(window, directory / f"block-{i:06d}.mov", playlist, root,
                                        audio_mode=audio_mode, channels=channels, timescale=timescale, final=False))
            window = []
    chunks.extend(window)
    level = 0
    while len(chunks) > exports.EXPORT_RENDER_BATCH:
        level += 1
        chunks = [_merge_window(chunks[i:i + exports.EXPORT_RENDER_BATCH], directory / f"group-{level}-{i:06d}.mov",
                                playlist, root, audio_mode=audio_mode, channels=channels, timescale=timescale, final=False)
                  for i in range(0, len(chunks), exports.EXPORT_RENDER_BATCH)]
    exports._render_checkpoint(83)
    if not single:
        _merge_window(chunks, output, playlist, root, audio_mode=audio_mode, channels=channels, timescale=timescale, final=True)
    final, coverage = verified_coverage(output, cuts, job.start_ts, job.end_ts, exports._run_media_tool)
    if audio_mode == "copy":
        _require_audio_copy_clock(final)
    if audio_mode == "normalize" and (not final.audio or final.audio.codec != "aac"):
        raise RuntimeError("portable_timeline_validation_failed")
    return output, final, coverage


def _original_clock(path, info):
    if path.suffix.lower() == ".mp4":
        return parse_video_clock(info.clock_metadata or {})
    # Matroska has no reliable nb_frames. Count packets, without decoding,
    # for bounded video-only inputs. Other streams use the existing remux.
    if path.suffix.lower() != ".mkv" or info.audio or not info.duration:
        raise RuntimeError("incompatible_segments")
    video = _video_info(info)
    streams = (info.clock_metadata or {}).get("streams", [])
    try:
        rate = Fraction(info.average_frame_rate or info.frame_rate)
        if rate <= 0 or (1000 / rate).denominator != 1 or path.stat().st_size > 32 * 1024**2:
            raise ValueError
    except (ValueError, TypeError, ZeroDivisionError):
        raise RuntimeError("incompatible_segments") from None
    if len(streams) != 1 or streams[0].get("start_pts") != 0 or video.get("time_base") != "1/1000":
        raise RuntimeError("incompatible_segments")
    result = exports._run_media_tool(["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)], timeout=30, read_paths=(path,))
    try:
        frames = int(result.stdout.strip())
        duration = Fraction(str(info.duration))
        if (result.returncode or result.stderr or frames <= 0 or rate <= 0
                or abs(frames / rate - duration) > Fraction(1, 1000)):
            raise ValueError
        return VideoClock(Fraction(1, 1000), duration, frames, rate, *info.size, info.duration)
    except (ValueError, TypeError, ZeroDivisionError):
        raise RuntimeError("incompatible_segments") from None


def _direct_windows(job, sources, plan, inputs, directory, root):
    cuts, chunks = [], []
    playlist = directory / "batch.txt"
    output = directory / "result.mp4"
    options = dict(audio_mode="none", channels=1, timescale=_BASE_TIMESCALE)
    batch = exports.EXPORT_RENDER_BATCH
    for base in range(0, len(plan), batch):
        parts = []
        for index, start, end in plan[base:base+batch]:
            exports._render_checkpoint(5 + int(len(cuts) * 76 / len(plan)))
            path = sources[index].path
            clock = _original_clock(path, inputs[path])
            cuts.append(WallCut(start, end, clock))
            parts.append((path, clock.duration))
        final = len(plan) <= batch
        target = output if final else directory / f"part-{base}.mov"
        chunks.append(_merge_window(parts, target, playlist, root, **options, final=final, originals=True))
    if len(chunks) > 1:
        _merge_window(chunks, output, playlist, root, **options, final=True)
    final, coverage = verified_coverage(output, cuts, job.start_ts, job.end_ts, exports._run_media_tool)
    return output, final, coverage


def render_portable_camera(job, sources, directory: Path, root: Path):
    plan = exports._checked_coverage_plan(job, [(source.start_ts, source.end_ts) for source in sources])
    inputs = exports._probe_sources([sources[index] for index, _, _ in plan])
    sound = [_audio_info(item) for item in inputs.values() if item.audio is not None]
    channels = min(max((int(info.get("channels") or 2) for info in sound), default=1), max(_AAC_LAYOUTS))
    normalize_sound = "normalize" if sound else "none"
    audio_options = ("copy", normalize_sound) if _copyable_audio(sources, plan, inputs) else (normalize_sound,)
    video_options = (True, False) if _copyable_video(sources, plan, inputs) else (False,)
    output = directory / "result.mp4"
    # AAC encoder priming may cause overlapping audio timestamps even for
    # equal stream headers. Keep the existing per-cut audio validation.
    if (3 <= len(plan) <= exports.EXPORT_RENDER_BATCH ** 2 and video_options[0] and not sound
            and all(_is_whole(sources[i], start, end) for i, start, end in plan)
            and len({sources[i].path.suffix.lower() for i, _, _ in plan}) == 1):
        with TemporaryDirectory(prefix="batch-", dir=directory) as staging:
            try:
                path, final, coverage = _direct_windows(job, sources, plan, inputs, Path(staging), root)
            except (RuntimeError, subprocess.TimeoutExpired) as exc:
                if isinstance(exc, RuntimeError) and str(exc) not in _FALLBACK_ERRORS:
                    raise
                exports._assert_sources_unchanged(sources)
            else:
                exports._assert_sources_unchanged(sources)
                path.replace(output)
                exports._render_checkpoint(95)
                return output, output.stat().st_size, final.playback_seconds, exports._sha256(output), coverage
    for copy_video in video_options:
        geometry = None if copy_video else _encode_geometry(inputs)
        for audio_mode in audio_options:
            # Drop abandoned copies before retrying so a failed alternative
            # never occupies space needed by the actual export.
            with TemporaryDirectory(prefix="render-", dir=directory) as staging:
                try:
                    path, final, coverage = _render_attempt(job, sources, plan, inputs, Path(staging), root, geometry=geometry,
                                                           audio_mode=audio_mode, channels=channels)
                except RuntimeError as error:
                    if (copy_video or audio_mode == "copy") and str(error) in _FALLBACK_ERRORS:
                        exports._assert_sources_unchanged(sources)
                        continue
                    raise
                exports._assert_sources_unchanged(sources)
                path.replace(output)
                exports._render_checkpoint(95)
                return output, output.stat().st_size, final.playback_seconds, exports._sha256(output), coverage
    raise RuntimeError("portable_timeline_validation_failed")
