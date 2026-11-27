"""Changing the display zone must never change the archive's clock."""
import os
import shutil
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.archive_exports import normalize_export_datetime
from app.services.archive_timing import segment_interval
from app.services.timezone_contract import TimezoneContext, local_day_storage_bounds, parse_api_timestamp
from recorder_core.media_process import media_command
from recorder_core.segment_time import (
    PART_STAMP, SEGMENT_FILENAME_CLOCK, parse_segment_start_time, part_name, recording_zone,
)


def test_writer_labels_both_folds_without_changing_absolute_time():
    zone = recording_zone("Europe/Berlin")
    instants = [datetime(2026, 10, 25, hour, 30, 2, 250000, tzinfo=UTC) for hour in [0, 1]]
    pattern = f"Front-{SEGMENT_FILENAME_CLOCK}.mkv"
    names = [part_name(pattern, "sub", instant.timestamp(), zone) for instant in instants]
    assert [name.name for name in names] == [
        "Front-ev4-sub-2026-10-25T02-30-02-250000+0200.mkv",
        "Front-ev4-sub-2026-10-25T02-30-02-250000+0100.mkv",
    ]
    assert all(PART_STAMP.search(name.name).group(1) == "sub" for name in names)
    assert [parse_segment_start_time(name) for name in names] == [instant.replace(tzinfo=None) for instant in instants]


def test_old_or_unqualified_names_cannot_supply_a_new_segment_time(tmp_path):
    for name in ["Front-2026-11-24-11-07-00.mkv", "Front-ev4-main-2026-11-24T06-07-00-000000Z.mp4"]:
        path = tmp_path / name
        path.touch()
        with pytest.raises(ValueError, match="requires_offset"):
            parse_segment_start_time(path)


@pytest.mark.skipif(os.name != "posix" or not shutil.which("ffmpeg"), reason="requires production-style FFmpeg")
def test_real_ffmpeg_names_use_the_nas_zone_not_the_process_default(tmp_path, monkeypatch):
    monkeypatch.setenv("TZ", "America/New_York")
    pattern = tmp_path / f"Front-{SEGMENT_FILENAME_CLOCK}.mkv"
    before = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    argv, env = media_command(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x90:rate=10",
         "-t", "0.5", "-c:v", "libx264", "-threads", "1", "-f", "segment",
         "-segment_time", "1", "-strftime", "1", str(pattern)],
        output_dir=tmp_path, timestamp_zone="Asia/Tokyo",
    )
    subprocess.run(argv, env=env, capture_output=True, check=True, timeout=15)
    output, = tmp_path.glob("*.mkv")
    assert output.name.endswith("+0900.mkv")
    assert before <= parse_segment_start_time(output) <= datetime.now(UTC).replace(tzinfo=None)


def test_local_day_respects_dst_and_export_matches_chronology_inputs():
    zone = recording_zone("Europe/Berlin")
    ctx = TimezoneContext(zone.key, zone)
    start, end = local_day_storage_bounds(date(2026, 10, 25), ctx)
    assert end - start == timedelta(hours=25)
    for offset, hour in [("+02:00", 0), ("+01:00", 1)]:
        wall = "2026-10-25T02:30:20.250" + offset
        utc = datetime(2026, 10, 25, hour, 30, 20, 250000)
        assert parse_api_timestamp(wall, ctx) == utc
        assert normalize_export_datetime(datetime.fromisoformat(wall), "start_ts", ctx) == utc


def test_finalization_time_cannot_extend_a_media_interval():
    start = datetime(2026, 11, 25, 11, 7)
    segment = SimpleNamespace(started_at=start, ended_at=None,
                              finalized_at=start + timedelta(hours=5), duration_sec=23)
    assert segment_interval(segment) == (start, start + timedelta(seconds=23))
    segment.duration_sec = 0
    assert segment_interval(segment) is None
