"""Compatibility response for the shared event archive resolver."""

from datetime import datetime

from app.core.permissions import user_has_permission
from app.services.event_workspace_playback import workspace_event_target


def archive_evidence(db, user, event):
    if not user_has_permission(user.role, "view_timeline"):
        return {"state": "forbidden"}
    archive = workspace_event_target(db, user, event, include_clip=True)
    if archive["state"] == "ready":
        archive.pop("segments")
        archive["timestamp_utc"] = datetime.fromisoformat(archive["timestamp_utc"].replace("Z", "+00:00")).isoformat()
        archive["url"] = "/chronology?camera_event=" + event["id"]
    return archive
