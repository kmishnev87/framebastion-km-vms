"""Opted-in silent image updates, isolated from the legacy device document."""
from datetime import datetime, timedelta

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.audit_event import AuditEvent
from app.models.workspace_layout import UserWorkspaceLayout


PREFIX = "push_preview:"
WAIT = timedelta(hours=2)
MAX_WAITING = 256
RETRY = timedelta(seconds=30)


def get(db: Session, device):
    return db.query(UserWorkspaceLayout).filter_by(
        user_id=device.user_id, workspace_key=PREFIX + device.device_id
    ).first()


def configure(db, device, enabled, *, reset=False):
    row = get(db, device)
    if enabled and row is None:
        db.add(UserWorkspaceLayout(user_id=device.user_id, workspace_key=PREFIX + device.device_id,
                                   layout={}, layout_version=1))
    elif row is not None:
        if not enabled:
            db.delete(row)
        elif reset:
            row.layout = {}


def waiting(row, now):
    values = (row.layout or {}).get("waiting", {})
    # All values are server-written naive UTC ISO timestamps.
    cutoff = now.isoformat()
    return {key: value for key, value in values.items() if value > cutoff}


def remember(row, event_id, now):
    values = waiting(row, now)
    values[event_id] = (now + WAIT).isoformat()
    row.layout = {**(row.layout or {}), "waiting": dict(list(values.items())[-MAX_WAITING:])}


def next_ready(db, row, now, defer):
    from app.services.camera_events import CATEGORY

    values = waiting(row, now)
    current = row.layout or {}
    if values != current.get("waiting", {}):
        row.layout = {**current, "waiting": values}
    if not values:
        return None
    retry = current.get("retry_at")
    if retry and (retry := datetime.fromisoformat(retry)) > now:
        if defer:
            defer(retry)
        return None
    # The exact IDs were accepted for delivery to this device. No history scan
    # or re-evaluation of unrelated cameras is needed on a JPEG wake.
    latest = db.query(AuditEvent.id).filter(
        AuditEvent.id.in_(values), AuditEvent.category == CATEGORY,
        or_(AuditEvent.event_metadata["camera_snapshot"].as_boolean().is_(True),
            AuditEvent.event_metadata["ai_snapshot"].as_boolean().is_(True)),
    ).order_by(AuditEvent.created_at, AuditEvent.id).first()
    return latest.id if latest else None


def finished(row, event_id, now, failure):
    values = waiting(row, now)
    retry = None
    if failure is None:
        values.pop(event_id, None)
    elif failure.permanent:
        values.clear()
    else:
        retry = (now + RETRY).isoformat()
    row.layout = {"waiting": values, "retry_at": retry}
