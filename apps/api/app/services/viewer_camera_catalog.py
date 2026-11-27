"""Reusable static viewer catalogue, with an independent lightweight status view."""
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import stat

from app.core.config import settings
from app.models.camera import Camera
from app.services.ai_recording import live_rule_overlay
from app.services.camera_stream_dimensions import read_dimensions

_STAMP_KEY = secrets.token_bytes(32)
# Exact facts used by the catalogue and its two camera-bound derived facts.
# Recorder status / heartbeat timestamps are deliberately not in this stamp.
_CONFIGURATION_FIELDS = (
    "name", "enabled", "protocol", "host", "port", "default_live_stream", "username", "password_encrypted",
    "rtsp_main_url", "rtsp_sub_url", "rtsp_host", "rtsp_port", "rtsp_transport",
    "onvif_path", "onvif_channel_id", "onvif_profile_token", "onvif_sub_profile_token",
)


def _directory_stamp(path):
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns
    except OSError:
        pass
    return None


def _current_cameras(db):
    return db.query(Camera).filter(Camera.deleted_at.is_(None)).order_by(Camera.name.asc()).all()


def list_catalog(db, *, live_allowed, include_status=True):
    return [
        {
            "id": camera.id,
            "name": camera.name,
            "enabled": bool(camera.enabled),
            "host": camera.host,
            "port": camera.port,
            **({"status": camera.status} if include_status else {}),
            "default_live_stream": camera.default_live_stream,
            "stream_dimensions": read_dimensions(camera),
            "ai_overlay": live_rule_overlay(camera) if live_allowed else None,
            "rtsp_main_url": bool(camera.rtsp_main_url),
            "rtsp_sub_url": bool(camera.rtsp_sub_url),
        }
        for camera in _current_cameras(db)
    ]


def snapshot_catalog(db, *, live_allowed, known_revision):
    rows = db.query(
        Camera.id, Camera.status, *(getattr(Camera, name) for name in _CONFIGURATION_FIELDS),
        Camera.recording_policy["revision"],
    ).filter(Camera.deleted_at.is_(None)).order_by(Camera.id).all()
    root = Path(settings.storage_previews)
    identity = (
        bool(live_allowed),
        _directory_stamp(root / ".camera-stream-dimensions"),
        _directory_stamp(root / ".ai-events" / "view-facts") if live_allowed else None,
        [(row[0], *row[2:]) for row in rows],
    )
    # The token is opaque; credentials in the identity are never serialized
    # for the viewer, nor exposed as a plain guessable hash.
    revision = hmac.new(_STAMP_KEY, json.dumps(identity, separators=(",", ":")).encode(),
                        hashlib.sha256).hexdigest()[:32]
    result = {"catalog_revision": revision, "statuses": [{"id": row[0], "status": row[1]} for row in rows]}
    if revision != known_revision:
        result["catalog"] = list_catalog(db, live_allowed=live_allowed, include_status=False)
    return result
