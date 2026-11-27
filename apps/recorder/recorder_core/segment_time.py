"""Local archive labels are unambiguous; Recorder persists only naive UTC."""
from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SEGMENT_FILENAME_CLOCK = "%Y-%m-%dT%H-%M-%S%z"
PART_FILENAME_CLOCK = "%Y-%m-%dT%H-%M-%S-%f%z"
# NAME_MAX is measured in bytes; reserve the longest supported segment suffix.
SEGMENT_LABEL_MAX_BYTES = 255 - len("-ev4-main-2000-01-01T00-00-00-000000+0000.mkv")
_CLOCK = r"\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}"
SEGMENT_STAMP = re.compile(rf"-({_CLOCK}(?:-\d{{6}})?[+-]\d{{4}})\.(?:mkv|mp4)$")
PART_STAMP = re.compile(rf"-ev4-(main|sub)-({_CLOCK}-\d{{6}}[+-]\d{{4}})\.(?:mkv|mp4)$")


def recording_zone(name: str | None = None) -> ZoneInfo:
    try:
        return ZoneInfo(str(name or "UTC").strip() or "UTC")
    except (ValueError, ZoneInfoNotFoundError):
        return ZoneInfo("UTC")


def part_name(pattern, role, start, zone: ZoneInfo) -> Path:
    prefix = Path(pattern).name.split("%", 1)[0]
    stamp = datetime.fromtimestamp(start, zone).strftime(PART_FILENAME_CLOCK)
    return Path(pattern).with_name(f"{prefix}ev4-{role}-{stamp}{Path(pattern).suffix}")


def parse_segment_start_time(file_path: Path) -> datetime:
    match = SEGMENT_STAMP.search(file_path.name)
    if not match:
        raise ValueError("segment_timestamp_requires_offset")
    stamp = match.group(1)
    pattern = PART_FILENAME_CLOCK if len(stamp) > 24 else SEGMENT_FILENAME_CLOCK
    return datetime.strptime(stamp, pattern).astimezone(UTC).replace(tzinfo=None)
