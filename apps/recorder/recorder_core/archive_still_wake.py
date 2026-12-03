"""Rearm only waiting stills covered by a file the Recorder just finalized."""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import text


def rearm_stills(conn, camera, start, end):
    if not os.getenv("AI_EVENT_ROOT") or conn.dialect.name != "postgresql":
        return False
    try:
        # Optional evidence work must never roll back the completed recording.
        with conn.begin_nested():
            return bool(conn.execute(text("""
                WITH waiting AS (
                    SELECT id FROM audit_events
                    WHERE category = 'camera_event_frame_work' AND event_type = 'camera_frame.snapshot_archive'
                      AND metadata ->> 'camera_id' = :camera
                      AND metadata ->> 'occurred' >= :start AND metadata ->> 'occurred' < :end
                      AND metadata ->> 'expires' > :now_stamp
                      AND created_at > :due
                    ORDER BY created_at, id
                    LIMIT 64 FOR UPDATE SKIP LOCKED
                )
                UPDATE audit_events SET created_at = :due WHERE id IN (SELECT id FROM waiting)
            """), {
                "camera": str(camera),
                "start": start.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds"),
                "end": end.replace(tzinfo=timezone.utc).isoformat(timespec="microseconds"),
                "now_stamp": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                "due": datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(milliseconds=100),
            }).rowcount)
    except Exception:
        return False  # The API's bounded safety retry covers a missed pulse.


def wake_stills():
    root = os.getenv("AI_EVENT_ROOT")
    if not root:
        return
    try:
        inbox = Path(root) / "inbox"
        inbox.mkdir(parents=True, exist_ok=True)
        fd = os.open(inbox / "archive-ready.wake", os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, b"1")
        finally:
            os.close(fd)
    except OSError:
        pass
