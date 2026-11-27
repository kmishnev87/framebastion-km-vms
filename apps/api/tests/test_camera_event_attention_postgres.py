"""The new attention contract on an owned disposable PostgreSQL database."""
from datetime import datetime, timedelta
from unittest.mock import patch
from types import SimpleNamespace
import uuid

from app.models import AuditEvent, Camera, User
from app.services import camera_events as events
from app.services.onvif_events import Signal
from app.services.schema_migrations import execute_migration_plan
from test_format_schema_stage1375_postgres import format_database, business_snapshot, pytestmark


def accept(db, at):
    camera = {"id": 1, "name": "Preserved camera"}
    with patch.object(events, "now_utc", lambda: at):
        return events.record_signal(db, {"device_id": "fixture", "cameras": [camera]}, camera,
            Signal("Motion/" + uuid.uuid4().hex, "motion", True, False, at, None, False, {}))


def test_personal_suppression_survives_reenable_without_acknowledging_shared_history(format_database):
    _, db = format_database
    execute_migration_plan(db)
    db.get(Camera, 1).enabled = True
    db.commit()
    now = events.now_utc()
    old = accept(db, now-timedelta(minutes=1))
    before = business_snapshot(db)
    events.save_preferences(db, 1, {"notifications": False})
    muted = accept(db, now)
    events.save_preferences(db, 1, {"notifications": True})
    page = events.list_camera_events(db, 1)
    assert page["total"] == page["unread_count"] == 2
    assert not any(item["read"] for item in page["items"])
    assert not events.event_notification_allowed(db, 1, page.get("preferences", {"notifications": True}), events.serialize(db.get(AuditEvent, muted)), events.timezone_context(db))
    assert events.automatic_read_ids(db, 1, [old, muted]) == {muted}
    assert events.list_camera_events(db, 2)["unread_count"] == 2
    assert business_snapshot(db) == before


def test_individual_schedules_round_trip_on_postgres_without_new_schema(format_database):
    _, db = format_database
    execute_migration_plan(db)
    before = business_snapshot(db)
    policy = {"notifications": True, "hours_enabled": True, "schedule_mode": "per_camera", "start_minute": 0, "end_minute": 0,
              "camera_schedules": {"1": {"start_minute": 1140, "end_minute": 420}}}
    events.save_preferences(db, 1, policy)
    saved = events.preferences(db, 1)[0]
    assert saved["camera_schedules"] == policy["camera_schedules"] and saved["schedule_mode"] == "per_camera"
    context = events.timezone_context(db)
    assert not events.notifications_allowed(saved, {"camera_id": 1}, context, at=datetime(2026, 11, 16, 12))
    assert events.notifications_allowed(saved, {"camera_id": 1}, context, at=datetime(2026, 11, 16, 20))
    assert events.notifications_allowed(saved, {"camera_id": 2}, context, at=datetime(2026, 11, 16, 12))
    assert business_snapshot(db) == before
