"""ONVIF capture can be removed only with an acknowledged, atomic policy fallback."""
import pytest
from fastapi import HTTPException

from app.routers import cameras
from app.schemas.ai_recording import RecordingPolicy
from app.schemas.camera import CameraUpdate
from app.services.ai_recording import effective_policy
from test_storage_recording_contract import FakeRequest, actor, add_camera, db


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.parametrize("source", ["camera", "legacy", "ai"])
def test_rtsp_protocol_change_keeps_the_recording_policy_valid(db, monkeypatch, enabled, source):
    row = add_camera(db)
    row.protocol, row.port, row.enabled = "onvif", 80, enabled
    row.events_enabled = source != "ai"
    row.recording_policy = None if source == "legacy" else {
        "schema_version": 1, "revision": 7,
        **RecordingPolicy(mode="events", source=source, profile="full_quality").model_dump(),
    }
    row.recording_signal_state = {"active": True}
    row.rtsp_main_url = "rtsp://127.0.0.1:554/main"
    db.commit()
    for name in ("wake_camera_events", "wake_ai_view", "create_event", "persist_verified_stream_dimensions",
                 "attach_test_preview_to_camera"):
        monkeypatch.setattr(cameras, name, lambda *args, **kwargs: None)

    draft = {"protocol": "rtsp", "port": 554, "rtsp_main_url": "rtsp://127.0.0.1:554/main",
             "manual_confirm_unverified": True}
    if source != "ai":
        with pytest.raises(HTTPException) as refused:
            cameras.update_camera(row.id, CameraUpdate(**draft), FakeRequest(), db, actor())
        assert refused.value.status_code == 409
        assert refused.value.detail["code"] == "confirm_event_recording_fallback"
        assert (row.protocol, row.enabled, row.events_enabled) == ("onvif", enabled, True)
        assert effective_policy(row)["source"] == "camera"
        draft["confirm_event_recording_fallback"] = True

    saved = cameras.update_camera(row.id, CameraUpdate(**draft), FakeRequest(), db, actor())
    assert saved.protocol == "rtsp"
    assert saved.enabled is enabled
    assert saved.events_enabled is False
    assert saved.rtsp_main_url == "rtsp://127.0.0.1:554/main"
    policy = effective_policy(row)
    if source == "ai":
        assert (policy["mode"], policy["source"], policy["revision"]) == ("events", "ai", 7)
    else:
        assert (policy["mode"], policy["source"], policy["profile"]) == ("continuous", "none", "none")
        assert policy["revision"] == (1 if source == "legacy" else 8)
        assert row.recording_mode == "always"
        assert set(row.recording_signal_state) == {"recording_cutoff_at"}
