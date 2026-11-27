"""NAS-wide opt-in, independent of personal alerts and saved camera policies."""
from datetime import datetime, timezone

from fastapi import HTTPException
from pydantic import ValidationError

from app.models.system_settings import SystemSettings
from app.schemas.ai_recording import GroupRecordingSettings
from app.services.audit_log import create_event


def group_settings(db, *, lock=False):
    if lock:
        row = db.query(SystemSettings).order_by(SystemSettings.id).with_for_update().first()
        value = row.group_recording if row else None
    else:
        row = db.query(SystemSettings.group_recording).order_by(SystemSettings.id).first()
        value = row[0] if row else None
    value = value if isinstance(value, dict) else {}
    names = GroupRecordingSettings.model_fields.keys()
    revision, since = value.get("revision"), value.get("changed_at")
    try:
        if type(revision) is not int or revision < 1 or not isinstance(since, str):
            raise ValueError
        datetime.fromisoformat(since).timestamp()
        parsed = GroupRecordingSettings.model_validate({key: value[key] for key in names}).model_dump()
    except (ValueError, KeyError, TypeError, OverflowError, ValidationError):
        return row, {**GroupRecordingSettings().model_dump(), "revision": 0}
    return row, {**parsed, "revision": revision}


def save_group_settings(db, payload, actor):
    row, current = group_settings(db, lock=True)
    if row is None:
        raise HTTPException(409, detail={"code": "system_not_initialized"})
    if current["revision"] != payload.expected_revision:
        raise HTTPException(409, detail={"code": "recording_group_setting_changed"})
    fields = payload.model_dump(exclude={"expected_revision"})
    if any(current[key] != value for key, value in fields.items()):
        current = {**fields, "revision": current["revision"] + 1}
        row.group_recording = {**current, "changed_at": datetime.now(timezone.utc).isoformat()}
        entry = create_event(db=db, actor=actor, category="settings", event_type="settings.group_recording_updated",
                             message_ru="Изменены настройки общей записи по событию",
                             message_en="Group event recording settings changed", metadata=fields, commit=False)
        if entry is None:
            raise RuntimeError("group_recording_audit_failed")
        db.commit()
    return current
