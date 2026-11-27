"""Playback/download point and rendered range use the same UTC interval."""
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from app.models.audit_event import AuditEvent
from app.models.recording import ArchiveRoot, RecordingSegment
from app.models.system_settings import SystemSettings
from app.models.user import User
from app.routers import chronology
from app.services.timezone_contract import TimezoneContext
from test_camera_events_api_stage172 import api


@pytest.mark.parametrize("suffix", ["", "+05:00"])
@pytest.mark.parametrize("name", [
    "camera-2026-11-24T16-05-00+0500.mp4",
    "camera-ev4-main-2026-11-24T16-05-00-000000+0500.mp4",
])
def test_recording_clock_agrees_with_the_range(suffix, name):
    ctx = TimezoneContext("Asia/Yekaterinburg", ZoneInfo("Asia/Yekaterinburg"))
    start = datetime(2026, 11, 24, 11, 5)
    segment = SimpleNamespace(
        source="recorder", started_at=start, ended_at=start + timedelta(minutes=5),
        finalized_at=None, duration_sec=300, relative_path=f"camera/{name}", file_path=name,
    )
    correct, wrong = 16, 11

    def parse(hour, minute):
        return chronology._parse_ts(f"2026-11-24T{hour:02d}:{minute:02d}:00" + suffix, "ts", ctx)

    for hour in (correct, wrong):
        instant = parse(hour, 7)
        ok = chronology._contains_target(segment, instant)
        lower, upper = parse(hour, 0), parse(hour, 15)
        clipped = chronology._clip_segment_to_range(
            segment, range_from=lower, range_to=upper,
        )
        assert (clipped is not None) == ok == (hour == correct)
        if ok:
            assert instant - start == timedelta(minutes=2)


def test_calendar_resolution_uses_nas_timezone_and_keeps_an_explicit_offset(api, monkeypatch):
    client, factory, _, application = api
    ctx = TimezoneContext("Europe/Berlin", ZoneInfo("Europe/Berlin"))
    application.include_router(chronology.router)
    monkeypatch.setattr(chronology, "timezone_context", lambda _: ctx)
    path = "/chronology/resolve-time"
    with factory() as db:
        db.get(User, 1).role = "viewer"
        db.commit()
    assert client.get(path, params={"ts": "2026-10-25T02:15:00.750"}).status_code == 403
    with factory() as db:
        db.get(User, 1).role = "operator"
        db.commit()
    assert client.get(path, params={"ts": "2026-10-25T02:15:00.750"}).json() == {
        "timestamp_utc": "2026-10-25T00:15:00.750000Z"}
    assert client.get(path, params={"ts": "2026-10-25T02:15:00.750+01:00"}).json() == {
        "timestamp_utc": "2026-10-25T01:15:00.750000Z"}
    assert client.get(path, params={"ts": "2026-02-30T02:15:00"}).status_code == 400


def test_camera_markers_and_archive_handoff_keep_both_folds_and_preroll(api, monkeypatch, tmp_path):
    client, factory, first_id, app = api
    app.include_router(chronology.router)
    # Keep the real timezone, SQL lookup and playback, replacing only the NAS mount.
    monkeypatch.setattr(chronology, "_resolve_segment_path", lambda row: tmp_path / row.relative_path)
    root_id = str(uuid4())
    expected = {}
    with factory() as db:
        db.add(SystemSettings(timezone="Europe/Berlin", system_initialized=True))
        db.add(ArchiveRoot(id=root_id, label="DST test", root_path=str(tmp_path)))
        first = db.get(AuditEvent, first_id)
        second = AuditEvent(id=str(uuid4()), category=first.category, event_type=first.event_type,
                            severity="info", message_ru="", message_en="", target_type="camera",
                            target_id="1", target_name="Front")
        db.add(second)
        for utc_hour, event in enumerate((first, second)):
            start = datetime(2026, 10, 25, utc_hour, 15)
            end = start + timedelta(minutes=1)
            when = start + timedelta(seconds=5, milliseconds=750)
            event.created_at = when
            event.event_metadata = {"occurred_at": when.isoformat() + "Z"}
            path = tmp_path / f"fold-{utc_hour}.mp4"
            path.write_bytes(b"synthetic file metadata only")
            segment = RecordingSegment(camera_id=1, file_path=str(path), relative_path=path.name,
                archive_root_id=root_id, archive_root_resolution_status="resolved", status="finalized",
                started_at=start, ended_at=end, finalized_at=end, duration_sec=60, size_bytes=path.stat().st_size)
            db.add(segment)
            db.flush()
            expected[event.id] = (utc_hour, when, segment.id)
        db.commit()

    markers = client.get("/camera-events/markers", params={"camera_ids": "1", "from": "2026-10-25T00:00:00Z",
                                                           "to": "2026-10-25T02:00:00Z"})
    assert markers.status_code == 200, markers.text
    rows = {item["id"]: item for item in markers.json()["items"]}
    assert set(rows) == set(expected)

    for event_id, (utc_hour, when, segment_id) in expected.items():
        assert rows[event_id]["timestamp_system"] == "2026-10-25T02:15:05"
        assert rows[event_id]["timestamp_utc"] == when.isoformat() + "Z"
        base = f"/camera-events/{event_id}"
        want = (when - timedelta(seconds=5)).isoformat()
        legacy = client.get(base + "/target", params={"mode": "archive"})
        assert legacy.status_code == 200, legacy.text
        assert legacy.json()["timestamp_system"] == "2026-10-25T02:15:00"
        assert legacy.json()["timestamp_utc"] == want + "+00:00"
        evidence = client.get(base + "/evidence")
        assert evidence.status_code == 200, evidence.text
        assert evidence.json()["archive"] == legacy.json()

        for mode in ("recordings", "chronology"):
            workspace = client.get(base + "/workspace-target", params={"mode": mode})
            assert workspace.status_code == 200, workspace.text
            target = workspace.json()
            assert target["state"] == "ready"
            assert target["timestamp_system"] == "2026-10-25T02:15:00.750"
            assert target["timestamp_utc"] == want + "Z"
            if mode == "recordings":
                assert target["segments"] == [{"segment_id": segment_id, "archive_root_id": root_id,
                    "recording_ref": f"segment:{segment_id}:root:{root_id}", "filename": f"fold-{utc_hour}.mp4",
                    "offset_sec": 0.75}]

        playback = client.get("/chronology/playback", params={"camera_id": 1, "ts": target["timestamp_utc"]})
        assert playback.status_code == 200, playback.text
        result = playback.json()
        assert result["segment_id"] == segment_id and result["offset_sec"] == 0.75
        assert result["file_start_system"] == "2026-10-25T02:15:00" + ("+01:00" if utc_hour else "+02:00")
