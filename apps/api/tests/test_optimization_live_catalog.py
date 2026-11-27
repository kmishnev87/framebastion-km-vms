import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import Camera
from app.routers.cameras import list_viewer_cameras
from app.services import ai_camera_view, viewer_camera_catalog as catalog
from app.services.camera_stream_dimensions import remember_dimensions
from test_stage14_history_large_totals_postgres import history_database


def _exercise(db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "storage_previews", str(tmp_path))
    viewer = SimpleNamespace(role="viewer")
    db.add(Camera(
        id=9, name="Cam A", storage_folder_name="camera-a", enabled=True, protocol="onvif",
        host="camera.invalid", port=554, rtsp_main_url="rtsp://viewer:fixture-secret@camera.invalid/main",
        onvif_profile_token="profile-main", status="recording", default_live_stream="main",
    ))
    db.commit()
    calls = []
    measurements = catalog.read_dimensions
    monkeypatch.setattr(catalog, "read_dimensions", lambda camera: calls.append(camera.id) or measurements(camera))
    request = lambda revision=None: list_viewer_cameras(db, viewer, snapshot=True, catalog_revision=revision)
    first = request()
    assert first["statuses"] == [{"id": 9, "status": "recording"}]
    assert first["catalog"][0]["rtsp_main_url"] is True and not first["catalog"][0]["stream_dimensions"]
    assert "fixture-secret" not in json.dumps(first)
    assert calls == [9]
    camera = db.get(Camera, 9)
    camera.status = "idle"
    db.commit()
    after_status = request(first["catalog_revision"])
    assert after_status == {"catalog_revision": first["catalog_revision"], "statuses": [{"id": 9, "status": "idle"}]}
    assert calls == [9]
    assert remember_dimensions(camera, "main", {"width": 1920, "height": 1080})
    after_size = request(first["catalog_revision"])
    assert after_size["catalog"][0]["stream_dimensions"] == {"main": {"width": 1920, "height": 1080}}
    assert ai_camera_view.remember(camera, {"profile_token": "profile-main", "supported": True})
    after_view = request(after_size["catalog_revision"])
    assert "catalog" in after_view and after_view["catalog_revision"] != after_size["catalog_revision"]
    camera.recording_policy = {"revision": 1}
    db.commit()
    after_rule = request(after_view["catalog_revision"])
    assert "catalog" in after_rule
    camera.name = "Adjusted"
    db.commit()
    after_name = request(after_rule["catalog_revision"])
    assert after_name["catalog"][0]["name"] == "Adjusted"
    assert list_viewer_cameras(db, viewer)[0]["status"] == "idle"  # legacy APK/browser
    db.delete(camera)
    db.commit()
    assert request(after_name["catalog_revision"])["catalog"] == []
    with pytest.raises(HTTPException) as forbidden:
        list_viewer_cameras(db, SimpleNamespace(role="unknown"), snapshot=True, catalog_revision=None)
    assert forbidden.value.status_code == 403


def test_viewer_catalog_sqlite_keeps_status_and_static_changes_separate(monkeypatch, tmp_path):
    engine = create_engine("sqlite://")
    Camera.__table__.create(engine)
    with Session(engine) as db:
        _exercise(db, monkeypatch, tmp_path)


def test_viewer_catalog_postgres_keeps_status_and_static_changes_separate(history_database, monkeypatch, tmp_path):
    with Session(history_database) as db:
        _exercise(db, monkeypatch, tmp_path)
