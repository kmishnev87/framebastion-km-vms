import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.config import settings
from app.db.session import Base
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.models.system_settings import SystemSettings
from app.routers.chronology import chronology_playback, chronology_ranges
from app.routers.recordings import collect_recording_files
from app.services.recording_retention import build_retention_plan
from app.services.recording_storage import (
    DEFAULT_ARCHIVE_ROOT_ID,
    ROOT_RESOLUTION_RESOLVED,
    ensure_archive_roots,
)
from app.services.timezone_contract import (
    local_day_storage_bounds,
    parse_api_timestamp,
    retention_cutoff_storage,
    timezone_context,
)


def actor():
    return SimpleNamespace(id=1, username="stage12_user", role="owner", is_active=True)


@pytest.fixture
def db():
    tmp = tempfile.TemporaryDirectory(prefix="stage12_timezone_")
    root = Path(tmp.name)
    original_storage_root = settings.storage_root
    settings.storage_root = str(root / "archive")
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        settings.storage_root = original_storage_root
        tmp.cleanup()


def add_settings(db, timezone_name="Asia/Yekaterinburg"):
    row = SystemSettings(
        system_initialized=True,
        timezone=timezone_name,
        language="ru",
        storage_path=settings.storage_root,
        recording_format="mkv",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def add_camera(db):
    camera = Camera(
        name="stage12_timezone_camera",
        storage_folder_name="stage12_timezone_camera",
        enabled=False,
        protocol="rtsp",
        host="127.0.0.1",
        port=554,
        recording_mode="always",
        default_live_stream="main",
        default_record_stream="main",
        retention_days=1,
        storage_quota_gb=50,
    )
    db.add(camera)
    db.commit()
    db.refresh(camera)
    return camera


def add_segment(db, camera, started_at, *, name="stage12.mkv", write_file=True):
    ensure_archive_roots(db)
    rel = f"kmvms/recordings/{camera.storage_folder_name}/{name}"
    path = Path(settings.storage_root) / rel
    if write_file:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stage12")
    segment = RecordingSegment(
        camera_id=camera.id,
        camera_name_snapshot=camera.name,
        camera_folder_snapshot=camera.storage_folder_name,
        file_path=str(path),
        relative_path=rel,
        started_at=started_at,
        ended_at=started_at + timedelta(minutes=10),
        duration_sec=600,
        size_bytes=7,
        stream_type="main",
        status="finalized",
        ownership="KM VMS",
        source="recorder",
        archive_root_id=DEFAULT_ARCHIVE_ROOT_ID,
        archive_root_resolution_status=ROOT_RESOLUTION_RESOLVED,
        archive_root_resolved_at=datetime.utcnow(),
        storage_namespace="kmvms/recordings",
        container_format="mkv",
        file_extension=".mkv",
        mime_type="video/x-matroska",
        finalized_at=started_at + timedelta(minutes=10),
    )
    db.add(segment)
    db.commit()
    db.refresh(segment)
    return segment


def test_timezone_utility_uses_system_settings_and_converts_naive_local_to_storage(db):
    add_settings(db, "Asia/Yekaterinburg")
    ctx = timezone_context(db)

    parsed = parse_api_timestamp("2026-05-10T10:00:00", ctx)
    aware = parse_api_timestamp("2026-05-10T10:00:00+05:00", ctx)

    assert ctx.name == "Asia/Yekaterinburg"
    assert parsed == aware == datetime(2026, 5, 10, 5, 0, 0)


def test_records_date_filter_uses_only_the_utc_bounds_of_the_local_day(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    evening = add_segment(db, camera, datetime(2026, 5, 9, 19, 0), name="first.mkv")
    morning = add_segment(db, camera, datetime(2026, 5, 10, 0, 30), name="morning.mkv")
    add_segment(db, camera, datetime(2026, 5, 9, 18, 59), name="before.mkv")
    add_segment(db, camera, datetime(2026, 5, 10, 19, 0), name="next-day.mkv")

    items = collect_recording_files(db, date_value="2026-05-10")
    names = {item["filename"] for item in items}

    assert names == {Path(evening.relative_path).name, Path(morning.relative_path).name}
    assert all(item["display_timezone"] == "Asia/Yekaterinburg" for item in items)
    assert any(item["started_at_system"].endswith("+05:00") for item in items)


def test_records_display_is_independent_of_the_local_filename(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(
        db,
        camera,
        datetime(2026, 5, 10, 5, 53, 25),
        name="stage12-camera-2026-05-10T10-53-25+0500.mkv",
    )

    item = collect_recording_files(db, date_value="2026-05-10")[0]

    assert item["created_at"] == "10.05.2026, 10:53:25"
    assert item["started_at_system"] == "2026-05-10T10:53:25+05:00"
    assert "15:53:25" not in item["created_at"]
    assert "15:53:25" not in item["started_at_system"]
    assert item["timestamp_display_semantic"] == "storage_utc_naive"
    assert item["started_at"] == "2026-05-10T05:53:25Z"

    db.query(SystemSettings).first().timezone = "UTC"
    db.commit()
    changed = collect_recording_files(db, date_value="2026-05-10")[0]
    assert changed["created_at"] == "10.05.2026, 05:53:25"
    assert changed["segment_id"] == item["segment_id"]
    assert changed["filename"] == item["filename"]


def test_records_display_converts_utc_naive_canonical_row_to_system_timezone(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(db, camera, datetime(2026, 5, 10, 5, 53, 25), name="stage12-utc-canonical.mkv")

    item = collect_recording_files(db, date_value="2026-05-10")[0]

    assert item["created_at"] == "10.05.2026, 10:53:25"
    assert item["started_at_system"] == "2026-05-10T10:53:25+05:00"
    assert item["timestamp_display_semantic"] == "storage_utc_naive"


def test_chronology_naive_and_offset_aware_inputs_find_existing_segments(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(db, camera, datetime(2026, 5, 10, 5, 0), name="stage12-2026-05-10T10-00-00+0500.mkv")

    naive = chronology_playback(camera_id=camera.id, ts="2026-05-10T10:05:00", db=db, current_user=actor())
    aware = chronology_playback(camera_id=camera.id, ts="2026-05-10T10:05:00+05:00", db=db, current_user=actor())
    ranges = chronology_ranges(
        camera_ids=str(camera.id),
        from_ts="2026-05-10T10:00:00",
        to_ts="2026-05-10T10:15:00",
        db=db,
        current_user=actor(),
    )

    assert naive["has_video"] is True
    assert naive["file_start_system"] == "2026-05-10T10:00:00+05:00"
    assert naive["timestamp_display_semantic"] == "storage_utc_naive"
    assert aware == naive
    assert ranges["timezone"]["id"] == "Asia/Yekaterinburg"
    first_range = ranges["items"][str(camera.id)]["ranges"][0]
    assert first_range["start_system"] == "2026-05-10T10:00:00+05:00"
    assert first_range["timestamp_display_semantic"] == "storage_utc_naive"


def test_chronology_local_input_does_not_match_a_different_utc_hour(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    local = add_segment(
        db,
        camera,
        datetime(2026, 5, 14, 6, 5),
        name="stage12-camera-2026-05-14T11-05-00+0500.mkv",
    )
    shifted = add_segment(
        db,
        camera,
        datetime(2026, 5, 14, 11, 5),
        name="stage12-camera-2026-05-14T16-05-00+0500.mkv",
    )

    result = chronology_playback(camera_id=camera.id, ts="2026-05-14T11:07:52", db=db, current_user=actor())

    assert result["has_video"] is True
    assert result["rel_path"] == local.relative_path
    assert result["rel_path"] != shifted.relative_path
    assert result["offset_sec"] == 172
    assert result["file_start_system"] == "2026-05-14T11:05:00+05:00"
    assert result["timestamp_display_semantic"] == "storage_utc_naive"


def test_chronology_local_input_uses_one_clock_for_the_second_camera(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    local = add_segment(db, camera, datetime(2026, 5, 14, 6, 25, 51), name="stage12-camera-2026-05-14T11-25-51+0500.mkv")
    add_segment(db, camera, datetime(2026, 5, 14, 11, 25, 51), name="stage12-camera-2026-05-14T16-25-51+0500.mkv")

    result = chronology_playback(camera_id=camera.id, ts="2026-05-14T11:27:51", db=db, current_user=actor())

    assert result["has_video"] is True
    assert result["rel_path"] == local.relative_path
    assert result["offset_sec"] == 120
    assert result["file_start_system"] == "2026-05-14T11:25:51+05:00"


def test_chronology_after_local_midnight_uses_the_previous_utc_day(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(db, camera, datetime(2026, 5, 14, 0, 35, 29), name="stage12-camera-2026-05-14T05-35-29+0500.mkv")
    local = add_segment(db, camera, datetime(2026, 5, 13, 19, 35, 42), name="stage12-camera-2026-05-14T00-35-42+0500.mkv")

    result = chronology_playback(camera_id=camera.id, ts="2026-05-14T00:37:42", db=db, current_user=actor())

    assert result["has_video"] is True
    assert result["rel_path"] == local.relative_path
    assert result["offset_sec"] == 120
    assert result["file_start_system"] == "2026-05-14T00:35:42+05:00"


def test_chronology_long_recovered_segment_beats_future_writing_segment(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    long_segment = add_segment(
        db,
        camera,
        datetime(2026, 5, 13, 20, 5, 41),
        name="stage12-camera-2026-05-14T01-05-41+0500.mkv",
    )
    long_segment.ended_at = datetime(2026, 5, 14, 7, 36, 57)
    long_segment.finalized_at = datetime(2026, 5, 14, 7, 36, 58)
    long_segment.duration_sec = 41476
    long_segment.size_bytes = 6_671_615_716
    long_segment.integrity_status = "ok_owned_finalized"
    long_segment.reconciliation_status = "ok_owned_finalized"
    add_segment(
        db,
        camera,
        datetime(2026, 5, 14, 7, 36, 58),
        name="stage12-camera-2026-05-14T12-36-58+0500.mkv",
    )
    db.commit()

    result = chronology_playback(camera_id=camera.id, ts="2026-05-14T12:04:47", db=db, current_user=actor())

    assert result["has_video"] is True
    assert result["segment_id"] == long_segment.id
    assert result["file_start"] == "2026-05-13T20:05:41Z"
    assert result["file_end"] == "2026-05-14T07:36:57Z"
    assert result["offset_sec"] == 39546
    assert result["file_start_system"] == "2026-05-14T01:05:41+05:00"
    assert result["timestamp_display_semantic"] == "storage_utc_naive"


def test_chronology_playback_does_not_fallback_to_future_segment(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(
        db,
        camera,
        datetime(2026, 5, 14, 7, 36, 58),
        name="stage12-camera-2026-05-14T12-36-58+0500.mkv",
    )

    result = chronology_playback(camera_id=camera.id, ts="2026-05-14T12:04:47", db=db, current_user=actor())

    assert result["has_video"] is False
    assert result["rel_path"] is None
    assert result["offset_sec"] == 0


def test_chronology_ranges_clip_in_utc_and_render_local_time(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    long_segment = add_segment(
        db,
        camera,
        datetime(2026, 5, 13, 20, 5, 41),
        name="stage12-camera-2026-05-14T01-05-41+0500.mkv",
    )
    long_segment.ended_at = datetime(2026, 5, 14, 7, 36, 57)
    long_segment.finalized_at = datetime(2026, 5, 14, 7, 36, 58)
    long_segment.duration_sec = 41476
    db.commit()

    ranges = chronology_ranges(
        camera_ids=str(camera.id),
        from_ts="2026-05-14T11:50:00",
        to_ts="2026-05-14T12:45:00",
        db=db,
        current_user=actor(),
    )

    item = ranges["items"][str(camera.id)]["ranges"][0]
    assert item["start"] == "2026-05-14T06:50:00Z"
    assert item["end"] == "2026-05-14T07:36:57Z"
    assert item["start_system"] == "2026-05-14T11:50:00+05:00"
    assert item["timestamp_display_semantic"] == "storage_utc_naive"


def test_chronology_offset_aware_input_finds_utc_storage_segment(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    add_segment(db, camera, datetime(2026, 5, 10, 5, 0), name="utc_existing.mkv")

    result = chronology_playback(camera_id=camera.id, ts="2026-05-10T10:05:00+05:00", db=db, current_user=actor())
    ranges = chronology_ranges(
        camera_ids=str(camera.id),
        from_ts="2026-05-10T10:00:00+05:00",
        to_ts="2026-05-10T10:15:00+05:00",
        db=db,
        current_user=actor(),
    )

    assert result["has_video"] is True
    assert result["offset_sec"] == 300
    assert result["display_timezone"] == "Asia/Yekaterinburg"
    assert result["file_start_system"] == "2026-05-10T10:00:00+05:00"
    assert result["timestamp_display_semantic"] == "storage_utc_naive"
    first_range = ranges["items"][str(camera.id)]["ranges"][0]
    assert first_range["start_system"] == "2026-05-10T10:00:00+05:00"
    assert first_range["timestamp_display_semantic"] == "storage_utc_naive"


def test_retention_cutoff_uses_system_timezone_calendar_day_dst_and_non_dst(db):
    berlin = timezone_context(None).__class__("Europe/Berlin", ZoneInfo("Europe/Berlin"))
    yeka = timezone_context(None).__class__("Asia/Yekaterinburg", ZoneInfo("Asia/Yekaterinburg"))

    spring_cutoff = retention_cutoff_storage(1, berlin, now_utc=datetime(2026, 3, 29, 10, 0))
    fall_cutoff = retention_cutoff_storage(1, berlin, now_utc=datetime(2026, 10, 25, 10, 0))
    yeka_cutoff = retention_cutoff_storage(1, yeka, now_utc=datetime(2026, 5, 10, 5, 0))

    assert spring_cutoff == datetime(2026, 3, 27, 23, 0)
    assert fall_cutoff == datetime(2026, 10, 23, 22, 0)
    assert yeka_cutoff == datetime(2026, 5, 8, 19, 0)


def test_retention_plan_marks_old_segment_by_system_local_day(db):
    add_settings(db, "Asia/Yekaterinburg")
    camera = add_camera(db)
    old = add_segment(db, camera, datetime.utcnow() - timedelta(days=3), name="old.mkv")
    add_segment(db, camera, datetime.utcnow(), name="new.mkv")

    plan = build_retention_plan(db, camera_id=camera.id)
    reasons = {item["segment_id"]: item["reason"] for item in plan["items"]}

    assert reasons[old.id] == "retention_days"
    assert plan["policy"]["days"][str(camera.id)]["boundary"] == "system_timezone_calendar_day"
