"""Explicit per-camera ingestion; separate from personal notifications/detection."""
from datetime import datetime, timezone

from fastapi import HTTPException

from app.services.onvif_events import DeviceClient, EventDeviceError


def camera_event_reception_selected(camera):
    """Explicit recording source wins; a pre-policy ONVIF opt-in is preserved."""
    if camera.protocol != "onvif":
        return False
    policy = camera.recording_policy
    if policy is None:
        return bool(camera.events_enabled)
    return bool(isinstance(policy, dict) and policy.get("schema_version") == 1
                and policy.get("mode") in {"continuous", "scheduled", "events"} and policy.get("source") == "camera")


def camera_activity_enabled(camera):
    # An archive switch may temporarily fence just the writer. It is not the
    # operator's camera toggle and must not end the ONVIF subscription.
    return bool(camera.enabled or camera.status == "storage_switch_paused")


def camera_event_reception_active(camera):
    """A disabled camera retains its source choice but does not receive events."""
    return camera_activity_enabled(camera) and camera_event_reception_selected(camera)


def after_activity_cutoff(cutoff, value):
    """ONVIF/AI observations and faults must belong to the current activation."""
    if not cutoff:
        return True
    try:
        boundary = datetime.fromisoformat(cutoff)
        boundary = boundary if boundary.tzinfo else boundary.replace(tzinfo=timezone.utc)
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        if isinstance(value, datetime):
            return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)) > boundary
    except (TypeError, ValueError):
        pass
    return False


def read_event_capabilities(*, host, port, username, password, onvif_path=None):
    client = None
    try:
        client = DeviceClient(host, port, username, password, onvif_path)
        return client.event_capabilities()
    except EventDeviceError as exc:
        if exc.code == "events_unsupported":
            return {"supported": False, "status": "unsupported", "kinds": []}
        return {"supported": None, "status": "unknown", "kinds": []}
    except Exception:
        return {"supported": None, "status": "unknown", "kinds": []}
    finally:
        if client is not None:
            client.close()  # No subscription was created by this capability read.


def validate_event_receiving(enabled, connection):
    if not enabled:
        return
    if connection.get("protocol") != "onvif":
        raise HTTPException(status_code=422, detail={"code": "event_reception_onvif_required"})
    result = read_event_capabilities(**{key: connection.get(key) for key in ("host", "port", "username", "password", "onvif_path")})
    if result["supported"] is not True:
        raise HTTPException(status_code=409, detail={"code": "event_reception_support_unconfirmed"})
