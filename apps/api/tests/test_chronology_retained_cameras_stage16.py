from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.models.camera import Camera
from app.routers import chronology, cameras
from app.routers.deps import get_db, get_current_user
from test_stage11_retention_automation import db, add_camera, add_segment
from test_stage14_final_chronology_selection import downloaded_bytes, overlap


def test_catalog_includes_only_retained_archives_and_preserves_snapshot_names(db):
    active = add_camera(db, name="Active")
    old = add_camera(db, name="Old__deleted_123_2")
    empty = add_camera(db, name="Empty__deleted_123_3")
    removed = add_camera(db, name="Gone__deleted_123_4")
    damaged = add_camera(db, name="Damaged__deleted_123_5")
    for camera in (old, empty, removed, damaged):
        camera.deleted_at = datetime(2026, 11, 14)
    recording, _ = add_segment(db, old, name="retained", days_ago=0)
    recording.camera_name_snapshot = "Original yard name"
    deleted, _ = add_segment(db, removed, name="removed", days_ago=0)
    deleted.deleted_at = datetime(2026, 11, 14)
    broken, _ = add_segment(db, damaged, name="damaged", days_ago=0)
    broken.status = "missing"
    db.commit()
    items = chronology.chronology_cameras(db, SimpleNamespace(role="viewer"))
    assert [row["id"] for row in items] == [active.id, old.id]
    assert items[1]["name"] == "Original yard name" and items[1]["deleted"]
    assert not items[1]["enabled"] and not items[1]["host"]
    assert not {"username", "password", "rtsp_main_url", "rtsp_sub_url"}.intersection(items[1])
    live = cameras.list_viewer_cameras(db, SimpleNamespace(role="owner"))
    assert [row["id"] for row in live] == [active.id]


def test_catalog_uses_latest_eligible_named_segment_even_with_newer_empty_names(db):
    from datetime import timedelta

    old = add_camera(db, name="Old__deleted_123_2")
    old.deleted_at = datetime(2026, 11, 14)
    rows = [add_segment(db, old, name=str(i), days_ago=0)[0] for i in range(5)]
    earliest = rows[0].started_at
    for i, row in enumerate(rows):
        row.started_at = earliest + timedelta(minutes=i)
    rows[0].camera_name_snapshot = "Historical"
    rows[1].camera_name_snapshot = "Last valid name"
    rows[2].camera_name_snapshot = ""
    rows[3].camera_name_snapshot = "Deleted clip"
    rows[3].deleted_at = datetime(2026, 11, 14)
    rows[4].camera_name_snapshot = "Not finalized"
    rows[4].status = "ready"
    db.commit()
    items = chronology.chronology_cameras(db, SimpleNamespace(role="viewer"))
    assert len(items) == 1 and items[0]["name"] == "Last valid name" and items[0]["deleted"]


def test_retained_camera_playback_and_download_keep_the_same_scoped_identity(db):
    camera, first, path, _, _, user, ts = overlap(db)
    camera.deleted_at = datetime(2026, 11, 14)
    camera.name = "Old__deleted_123_2"
    first.camera_name_snapshot = "Old_archive_name"
    db.commit()
    assert chronology.chronology_playback(camera.id, ts, db, user)["has_video"]
    token = chronology.issue_chronology_download_token(camera.id, ts, db, user)
    assert token["segment_id"] == first.id
    response = chronology.chronology_download_current_recording(camera.id, ts, token["media_token"], db)
    assert downloaded_bytes(response) == path.read_bytes() == b"first-recording"
    assert "Old_archive_name" in response.headers["content-disposition"]
    assert "__deleted_" not in response.headers["content-disposition"]


def test_retained_catalog_still_requires_timeline_permission(db):
    app = FastAPI()
    app.include_router(chronology.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, role="unknown")
    with TestClient(app) as client:
        assert client.get("/chronology/cameras").status_code == 403
        assert client.get("/chronology/next-recording", params={"camera_ids": "1", "after": "2026-11-10T00:00:00Z"}).status_code == 403


def test_next_recording_crosses_day_and_respects_camera_selection(db):
    camera, first, _, _, _, user, _ = overlap(db)
    other = add_camera(db, name="Not selected")
    after = "2026-11-01T23:55:00Z"
    assert chronology.next_recording(str(other.id), after, db, user) == {"next": None}
    result = chronology.next_recording(f"{other.id},{camera.id}", after, db, user)
    assert result["next"]["timestamp_utc"].startswith(first.started_at.isoformat())
    assert result["next"]["timestamp_utc"] > "2026-11-01T23:59:59"
