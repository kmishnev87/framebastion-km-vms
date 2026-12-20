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


def test_restore_changes_counter_epoch_but_restarts_do_not(format_database):
    _, db = format_database
    execute_migration_plan(db)
    events.initialize_attention(db)
    db.commit()
    before = events.attention_metadata(db)
    events.reset_restored_badge_epoch(db)
    db.commit()
    restored = events.attention_metadata(db)
    assert restored["epoch"] != before["epoch"]
    assert restored["revision"] == 1
    events.initialize_attention(db, reconcile=True)
    assert events.attention_metadata(db)["epoch"] == restored["epoch"]


def test_publish_in_reverse_order_across_two_transactions(format_database):
    from sqlalchemy.orm import Session
    from app.services.mobile_push import _delivery_time, _after
    engine, db = format_database
    execute_migration_plan(db)
    events.initialize_attention(db)
    db.commit()
    now = events.now_utc()

    def stage(session, at):
        row = AuditEvent(id=str(uuid.uuid4()), created_at=at, category=events.CATEGORY,
            event_type="camera.motion", severity="info", message_ru="", message_en="",
            target_type="camera", target_id="1", target_name="Test",
            event_metadata={"occurred_at": at.isoformat()+"Z"})
        session.add(row)
        session.flush()
        return row

    with Session(engine) as other:
        slow = stage(db, now - timedelta(seconds=2))
        fast = stage(other, now)
        for session, row in ((other, fast), (db, slow)):
            events.touch_attention(session, publishing=row, unread_delta=1, history_delta=1)
            session.commit()
            if row is fast:
                cursor = events.cursor_for(fast)
                device = SimpleNamespace(cursor_id=fast.id, cursor_at=fast.created_at)
        updated = events.updates(other, 1, cursor)
        assert [x["id"] for x in updated["items"]] == [slow.id]
        assert events.updates(other, 1, updated["cursor"])["items"] == []
        assert events.event_query(other).filter(_after(device, _delivery_time(other))).one().id == slow.id
        assert events.serialize(slow)["occurred_at"] == (now - timedelta(seconds=2)).isoformat()+"Z"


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
