import json

from app.core.security import encrypt_text
from app.routers.camera_connection_helpers import (
    register_onvif_probe_proof, resolve_test_connection_payload,
    resolve_rtsp_management_path, saved_stream_path,
)
from app.routers.camera_onvif_routes import safe_onvif_management_payload
from app.schemas.camera import safe_rtsp_management_value
from test_storage_recording_contract import db, add_camera


def test_rtsp_test_and_save_restore_identical_hidden_main_and_sub_paths(db):
    camera = add_camera(db)
    camera.rtsp_main_url = "rtsp://example.invalid/main?token=main-private&channel=1"
    camera.rtsp_sub_url = "rtsp://example.invalid/sub?password=sub-private&channel=1"
    camera.password_encrypted = encrypt_text("test-credential")
    db.commit()
    payload = {"camera_id": camera.id, "rtsp_main_url": safe_rtsp_management_value(camera.rtsp_main_url),
               "rtsp_sub_url": safe_rtsp_management_value(camera.rtsp_sub_url)}
    tested = resolve_test_connection_payload(db, payload)
    for role in ("main", "sub"):
        key = f"rtsp_{role}_url"
        saved = resolve_rtsp_management_path(tested, role, stored=getattr(camera, key))
        assert saved == saved_stream_path(getattr(camera, key))
        assert saved_stream_path(tested[key]) == saved


def test_onvif_public_paths_hide_secrets_but_server_proof_restores_exact_profile():
    payload = {"protocol": "onvif", "host": "example.invalid", "port": 80,
               "rtsp_host": "example.invalid", "rtsp_port": 554, "username": "test-user",
               "password": "test-password", "onvif_profile_token": "main", "onvif_sub_profile_token": "sub"}
    profiles = [
        {"token": "main", "stream_uri": "rtsp://user:private@example.invalid/main?token=main-private#secret-fragment"},
        {"token": "sub", "stream_path": "/sub?password=sub-private&channel=2"},
    ]
    token = register_onvif_probe_proof(payload, profiles=profiles)
    visible = safe_onvif_management_payload({"profiles": profiles, "nested": {"display_endpoint": profiles[0]["stream_uri"]}})
    text = json.dumps(visible)
    assert "main-private" not in text and "sub-private" not in text
    assert "secret-fragment" not in text and "user:private@" not in text
    payload.update(onvif_probe_token=token, rtsp_main_url=visible["profiles"][0]["stream_uri"], rtsp_sub_url=visible["profiles"][1]["stream_path"])
    assert "token=main-private" in resolve_rtsp_management_path(payload, "main")
    assert "password=sub-private" in resolve_rtsp_management_path(payload, "sub")
    assert "main-private" not in resolve_rtsp_management_path({**payload, "host": "other.invalid"}, "main")
