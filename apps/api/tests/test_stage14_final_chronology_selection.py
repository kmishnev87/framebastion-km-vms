"""F06: one available source for playback/download, with scoped identity."""
import asyncio
from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException, Response

from app.models.user import User
from app.models.system_settings import SystemSettings
from app.routers import chronology
from app.services.ai_event_evidence import archive_evidence
from app.services.event_workspace_playback import workspace_event_target
from test_stage11_retention_automation import db, add_camera, add_segment


def downloaded_bytes(response):
    async def collect():
        return b"".join([chunk async for chunk in response.body_iterator])
    return asyncio.run(collect())


def overlap(db):
    camera = add_camera(db)
    first, first_path = add_segment(db, camera, name="first", days_ago=0)
    second, second_path = add_segment(db, camera, name="second", days_ago=0)
    start = datetime(2026, 11, 5, 3, 0)
    for row, offset in [(first, 0), (second, 30)]:
        row.started_at = start + timedelta(seconds=offset)
        row.ended_at = row.started_at + timedelta(seconds=120)
        row.finalized_at = row.ended_at
        row.duration_sec = 120
    user = User(username="selection-synthetic-owner", role="owner", password_hash="unused-synthetic")
    db.add(user)
    db.commit()
    first_path.write_bytes(b"first-recording")
    second_path.write_bytes(b"second-recording")
    return camera, first, first_path, second, second_path, user, (start + timedelta(seconds=45)).isoformat() + "Z"


def test_playback_token_and_download_choose_same_overlapping_source(db):
    camera, first, path, second, _, user, ts = overlap(db)
    playback = chronology.chronology_playback(camera.id, ts, db, user)
    assert playback["segment_id"] == first.id
    token = chronology.issue_chronology_download_token(camera.id, ts, db, user)
    assert token["segment_id"] == first.id
    response = chronology.chronology_download_current_recording(camera.id, ts, token["media_token"], db)
    assert downloaded_bytes(response) == path.read_bytes() == b"first-recording"
    pinned = chronology.issue_chronology_download_token(camera.id, ts, db, user,
        segment_id=second.id, archive_root_id=second.archive_root_id)
    assert pinned["segment_id"] == second.id


def test_batch_keeps_order_exact_event_source_and_individual_stream_grants(db):
    from app.services.media_tokens import validate_media_token
    from pydantic import ValidationError

    camera, first, _, second, _, user, ts = overlap(db)
    empty = add_camera(db, name="Camera with no clips")
    request = chronology.PlaybackBatch(ts=ts, items=[
        {"camera_id": empty.id},
        {"camera_id": camera.id},
        {"camera_id": camera.id, "playback_ref": chronology._playback_ref(second)},
    ])
    headers = Response()
    results = chronology.chronology_playback_batch(request, headers, db, user)["items"]
    assert headers.headers["Cache-Control"] == "no-store"
    assert [result["camera_id"] for result in results] == [empty.id, camera.id, camera.id]
    assert results[0]["has_video"] is False and "media_token" not in results[0]
    for result, expected in zip(results[1:], (first, second)):
        assert result["segment_id"] == expected.id
        assert result["token_type"] == "media" and result["expires_in"] > 0
        assert validate_media_token(db, token=result["media_token"], scope="chronology",
            resource=chronology._chronology_media_resource(expected), permission="view_timeline").id == user.id
    with pytest.raises(ValidationError):
        chronology.PlaybackBatch(ts=ts, items=[{"camera_id": camera.id}] * 17)


def test_missing_first_candidate_falls_back_but_old_token_cannot_authorize_other_file(db):
    camera, first, first_path, second, second_path, user, ts = overlap(db)
    old = chronology.issue_chronology_download_token(camera.id, ts, db, user)
    first_path.unlink()  # Only this test's synthetic file.
    playback = chronology.chronology_playback(camera.id, ts, db, user)
    assert playback["has_video"] and playback["segment_id"] == second.id
    token = chronology.issue_chronology_download_token(camera.id, ts, db, user)
    response = chronology.chronology_download_current_recording(camera.id, ts, token["media_token"], db)
    assert downloaded_bytes(response) == second_path.read_bytes() == b"second-recording"
    with pytest.raises(HTTPException) as stale:
        chronology.chronology_download_current_recording(camera.id, ts, old["media_token"], db)
    assert stale.value.status_code == 403
    with pytest.raises(HTTPException) as pinned_missing:
        chronology.issue_chronology_download_token(camera.id, ts, db, user,
            segment_id=first.id, archive_root_id=first.archive_root_id)
    assert pinned_missing.value.status_code == 409
    second_path.unlink()
    unavailable = chronology.chronology_playback(camera.id, ts, db, user)
    assert not unavailable["has_video"] and unavailable["availability_status"] == "unavailable"
    with pytest.raises(HTTPException) as unavailable_token:
        chronology.issue_chronology_download_token(camera.id, ts, db, user)
    assert unavailable_token.value.status_code == 409
    with pytest.raises(HTTPException) as unauthenticated:
        chronology.chronology_download_current_recording(camera.id, ts, None, db)
    assert unauthenticated.value.status_code == 401


def test_pinned_identity_must_cover_requested_time_and_camera(db):
    camera, first, _, second, _, user, ts = overlap(db)
    other_camera = add_camera(db, name="other-synthetic-camera")
    for camera_id, timestamp in [(other_camera.id, ts), (camera.id, "2026-11-06T03:00:00Z")]:
        with pytest.raises(HTTPException) as invalid:
            chronology.issue_chronology_download_token(camera_id, timestamp, db, user,
                segment_id=first.id, archive_root_id=first.archive_root_id)
        assert invalid.value.status_code == 404


def test_event_in_non_utc_display_opens_the_exact_utc_file_not_the_clock_alike(db):
    camera, first, _, second, _, user, _ = overlap(db)
    db.add(SystemSettings(timezone="Asia/Yekaterinburg"))
    for segment, name, slot, utc_hour in (
        (first, "camera-2026-11-24T11-05-00+0500.mp4", "11", 6),
        (second, "camera-ev4-main-2026-11-24T16-05-00-250000+0500.mp4", "16", 11),
    ):
        segment.started_at = datetime(2026, 11, 24, utc_hour, 5, 0, 250000)
        segment.ended_at = segment.finalized_at = datetime(2026, 11, 24, utc_hour, 10, 0, 250000)
        segment.duration_sec = 300
        previous = chronology._resolve_segment_path(segment)
        path = previous.with_name(name)
        path.write_bytes(slot.encode())
        segment.file_path = str(path)
        segment.relative_path = str(segment.relative_path).rsplit("/", 1)[0] + "/" + name
    db.commit()
    event = {"id": "fixture", "camera_id": camera.id, "camera_name": camera.name,
             "occurred_at": "2026-11-24T06:07:00.750000Z"}
    workspace = workspace_event_target(db, user, event)
    assert workspace["state"] == "ready"
    assert workspace["timestamp_system"] == "2026-11-24T11:06:55.750"
    assert workspace["timestamp_utc"] == "2026-11-24T06:06:55.750000Z"
    assert [(seg["segment_id"], seg["offset_sec"]) for seg in workspace["segments"]] == [(first.id, 115.5)]
    ai = archive_evidence(db, user, event)
    assert ai["state"] == "ready"
    assert ai["timestamp_utc"] == "2026-11-24T06:06:55.750000+00:00"
    assert chronology.chronology_playback(camera.id, event["occurred_at"], db, user)["segment_id"] == first.id
    assert chronology.chronology_playback(camera.id, "2026-11-24T16:07:00", db, user)["segment_id"] == second.id
    first.deleted_at = datetime(2026, 11, 25)
    first.status = "deleted"
    db.commit()
    assert workspace_event_target(db, user, event)["state"] == "deleted"
    assert archive_evidence(db, user, event)["state"] == "deleted"
