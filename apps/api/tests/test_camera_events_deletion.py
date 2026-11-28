"""Shared event deletion never owns the archive or the administrative audit."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest

from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.models.user import User
from app.services import camera_events as events
from app.services.onvif_events import Signal
from test_camera_events_api_stage172 import api


def administrator(factory):
    with factory() as db:
        db.get(User, 1).role = "admin"
        db.commit()


def test_unfiltered_history_reuses_its_count_without_changing_filtered_totals(api):
    from sqlalchemy import event as sql_event

    _, factory, _, _ = api
    with factory() as db:
        statements = []
        engine = db.get_bind()

        def heard(_connection, _cursor, statement, _parameters, _context, _many):
            if "history_count" in statement:
                statements.append(statement.lower())

        sql_event.listen(engine, "before_cursor_execute", heard)
        try:
            full = events.list_camera_events(db, 1)
            empty_page = events.list_camera_events(db, 1, offset=1000)
            filtered = events.list_camera_events(db, 1, camera_id=999)
        finally:
            sql_event.remove(engine, "before_cursor_execute", heard)
    assert full["history_count"] == full["total"] == empty_page["total"] == 1
    assert empty_page["items"] == []
    assert filtered["history_count"] == 1 and filtered["total"] == 0
    assert [query.count("count(") for query in statements] == [2, 2, 3]  # History plus the unread fallback.


@pytest.mark.parametrize("role", ["viewer", "operator"])
def test_view_only_users_cannot_delete_shared_history(api, role):
    client, factory, identifier, _ = api
    with factory() as db:
        db.get(User, 1).role = role
        db.commit()
    snapshot = client.get("/camera-events").json()
    assert client.post("/camera-events/delete", json={"ids": [identifier]}).status_code == 403
    assert client.post("/camera-events/delete-all", json={"through": snapshot["read_cursor"]}).status_code == 403
    assert client.get("/camera-events").json()["total"] == 1


def test_selection_deletes_only_camera_episodes_and_all_their_markers(api):
    client, factory, identifier, _ = api
    administrator(factory)
    audit_id = str(uuid.uuid4())
    with factory() as db:
        db.add(User(id=2, username="other-viewer", password_hash="test-only", role="viewer", is_active=True))
        db.add(AuditEvent(id=audit_id, created_at=events.now_utc(), category="system", event_type="system.test",
            severity="info", message_ru="test audit", message_en="test audit", event_metadata={}))
        db.add(RecordingSegment(camera_id=1, file_path="/not-mounted/retained.mkv", relative_path="retained.mkv",
            started_at=events.now_utc(), status="ready", container_format="mkv"))
        db.commit()
        events.mark_read(db, 1, [identifier])
        events._insert_read_markers(db, 2, [db.get(AuditEvent, identifier)], automatic=True)
        db.commit()
        events.save_preferences(db, 1, {"notifications": False})
    result = client.post("/camera-events/delete", json={"ids": [identifier, identifier, audit_id, str(uuid.uuid4())]})
    assert result.status_code == 200 and result.json()["deleted"] == 1
    assert client.post("/camera-events/delete", json={"ids": [identifier]}).json()["deleted"] == 0
    with factory() as db:
        assert db.get(AuditEvent, audit_id) is not None
        assert db.query(AuditEvent).filter(AuditEvent.category == events.READ_CATEGORY,
                                           AuditEvent.target_id.is_not(None)).count() == 0
        assert db.query(AuditEvent).filter(AuditEvent.event_type == "cameras.events.deleted").count() == 1
        assert db.query(RecordingSegment).count() == 1 and db.get(Camera, 1).enabled is True
        assert events.preferences(db, 1)[0]["notifications"] is False
    assert client.get(f"/camera-events/{identifier}/target?mode=live").status_code == 404
    assert client.get("/camera-events").json()["unread_count"] == 0
    # A later real signal remains receivable; deleting history does not disable it.
    with factory() as db:
        group = {"device_id": "device", "cameras": [{"id": 1, "name": "Front", "profile_token": "p"}]}
        assert events.record_signal(db, group, group["cameras"][0],
            Signal("Motion", "motion", True, False, events.now_utc(), None, True, {}))
    assert client.get("/camera-events").json()["total"] == 1


def test_delete_all_uses_full_snapshot_not_filters_or_one_page_and_keeps_newer(api):
    client, factory, identifier, _ = api
    administrator(factory)
    with factory() as db:
        db.add_all([AuditEvent(id=str(uuid.uuid4()), created_at=events.now_utc()-timedelta(days=8),
            category=events.CATEGORY, event_type="camera.other", severity="info", message_ru="", message_en="",
            target_type="camera", target_id="1", target_name="Front", event_metadata={}) for _ in range(1005)])
        events.touch_attention(db, unread_delta=1005, history_delta=1005)
        db.commit()
        events.mark_read(db, 1, [identifier])
    snapshot = client.get("/camera-events", params={"since": events.now_utc().replace(tzinfo=timezone.utc).isoformat(), "limit": 1}).json()
    assert snapshot["total"] == 0 and snapshot["history_count"] == 1006
    newest = str(uuid.uuid4())
    with factory() as db:
        db.add(AuditEvent(id=newest, created_at=events.now_utc()+timedelta(seconds=1), category=events.CATEGORY,
            event_type="camera.motion", severity="info", message_ru="", message_en="", event_metadata={}))
        events.touch_attention(db)
        db.commit()
    response = client.post("/camera-events/delete-all", json={"through": snapshot["read_cursor"]})
    assert response.status_code == 200 and response.json()["deleted"] == 1006
    remaining = client.get("/camera-events").json()
    assert remaining["history_count"] == 1 and remaining["items"][0]["id"] == newest
    assert client.post("/camera-events/delete-all", json={"through": snapshot["read_cursor"]}).json()["deleted"] == 0


def test_list_counts_and_mass_actions_share_the_boundary_during_an_insert(api, monkeypatch):
    client, factory, first, _ = api
    administrator(factory)
    cursor_for = events.cursor_for
    later = str(uuid.uuid4())
    inserted = False

    def capture(row):
        nonlocal inserted
        cursor = cursor_for(row)
        if not inserted:
            inserted = True
            with factory() as db:
                db.add(AuditEvent(id=later, created_at=row.created_at + timedelta(seconds=1), category=events.CATEGORY,
                    event_type="camera.motion", severity="info", message_ru="", message_en="", event_metadata={}))
                events.touch_attention(db, unread_delta=1, history_delta=1)
                db.commit()
        return cursor

    monkeypatch.setattr(events, "cursor_for", capture)
    page = client.get("/camera-events").json()
    assert [value["id"] for value in page["items"]] == [first]
    assert page["history_count"] == page["total"] == page["unread_count"] == 1
    boundary = {"through": page["read_cursor"]}
    assert client.post("/camera-events/read-all", json=boundary).json()["marked"] == 1
    assert client.post("/camera-events/delete-all", json=boundary).json()["deleted"] == 1
    next_page = client.get("/camera-events").json()
    assert [value["id"] for value in next_page["items"]] == [later]
    assert next_page["unread_count"] == 1


def test_history_confirmation_only_deletes_exact_ids_even_if_late_commit_is_older(api, monkeypatch):
    monkeypatch.setattr(events, "MAX_EVENTS", 0)  # Temporarily above the normal cleanup cap.
    client, factory, first, _ = api
    forbidden = client.post("/camera-events/selections/history-delete")
    assert forbidden.status_code == 403
    administrator(factory)
    prepared = client.post("/camera-events/selections/history-delete")
    assert prepared.status_code == 200 and prepared.json()["count"] == 1
    older, tied = [str(uuid.UUID(int=value)) for value in (1, 2)]
    with factory() as db:
        bound = db.get(AuditEvent, first).created_at
        for event_id, stamp in [(older, bound - timedelta(seconds=2)), (tied, bound)]:
            db.add(AuditEvent(id=event_id, created_at=stamp, category=events.CATEGORY,
                event_type="camera.motion", severity="info", message_ru="", message_en="", event_metadata={}))
        events.touch_attention(db, unread_delta=2, history_delta=2)
        db.commit()
    path = f"/camera-events/selections/{prepared.json()['id']}/delete"
    assert client.post(path, json={}).json()["deleted"] == 1
    assert client.post(path, json={}).json()["deleted"] == 0
    remaining = client.get("/camera-events").json()
    assert remaining["total"] == remaining["history_count"] == remaining["unread_count"] == 2
    assert {row["id"] for row in remaining["items"]} == {older, tied}


def test_cleanup_under_cap_skips_legacy_scan_and_count_without_changing_age_limit(api):
    from sqlalchemy import event as sql_event

    _, factory, normal, _ = api
    with factory() as db:
        system_topic, expired = (str(uuid.uuid4()) for _ in range(2))
        instant = events.now_utc()
        for event_id, stamp, meta in [
            (system_topic, instant, {"topic": events.SERVICE_HISTORY_TOPICS[0]}),
            (expired, instant - timedelta(days=events.RETENTION_DAYS + 1), {}),
        ]:
            db.add(AuditEvent(id=event_id, created_at=stamp, category=events.CATEGORY, event_type="camera.other",
                severity="info", message_ru="", message_en="", event_metadata=meta))
        events.touch_attention(db, unread_delta=2, history_delta=2)
        db.commit()
        events.mark_read(db, 1, [expired])
        captured = []
        engine = db.get_bind()

        def heard(_connection, _cursor, sql, args, _context, _many):
            captured.append((sql.lower(), args))

        sql_event.listen(engine, "before_cursor_execute", heard)
        try:
            assert events.cleanup_history(db, include_legacy=False) == 1
        finally:
            sql_event.remove(engine, "before_cursor_execute", heard)
        assert not any("count(" in query or events.MAX_EVENTS in args or '$."topic"' in args
                       for query, args in captured)
        assert events.cleanup_history(db) == 1
        page = events.list_camera_events(db, 1)
        assert page["total"] == page["history_count"] == page["unread_count"] == 1
        assert [row["id"] for row in page["items"]] == [normal]


def test_retention_checks_count_again_after_locking_selected_rows(api, monkeypatch):
    _, factory, original, _ = api
    with factory() as db:
        newest = str(uuid.uuid4())
        stamp = db.get(AuditEvent, original).created_at
        db.add(AuditEvent(id=newest, created_at=stamp+timedelta(seconds=1), category=events.CATEGORY,
            event_type="camera.motion", severity="info", message_ru="", message_en="", event_metadata={}))
        events.touch_attention(db, unread_delta=1, history_delta=1)
        db.commit()
        monkeypatch.setattr(events, "MAX_EVENTS", 1)
        lock = events._lock_attention
        observed = 0

        def after_competing_delete(db):
            nonlocal observed
            observed += 1
            # Simulate the state at READ COMMITTED after the other writer
            # reached the shared count first, before this pass locks it.
            if observed == 1:
                assert events.event_query(db).filter(AuditEvent.id == newest).delete() == 1
                row = lock(db)
                row.event_metadata = {**row.event_metadata, "history_count": 1, "unread_count": 1}
                db.flush()
            return lock(db)

        monkeypatch.setattr(events, "_lock_attention", after_competing_delete)
        assert events.cleanup_history(db, include_legacy=False) == 0
        assert observed == 1
        assert [row.id for row in events.event_query(db)] == [original]


def test_legacy_generation_invalidates_count_and_next_write_reconciles(api):
    _, factory, current, _ = api
    with factory() as db:
        events.initialize_attention(db)
        db.commit()
        prior = events.attention_metadata(db)
        assert events._stored_history_count(prior) == 1
        imported = str(uuid.uuid4())
        db.add(AuditEvent(id=imported, created_at=events.now_utc(), category=events.CATEGORY,
            event_type="camera.motion", severity="info", message_ru="", message_en="", event_metadata={}))
        state = db.get(AuditEvent, events.ATTENTION_STATE_ID)
        state.event_metadata = {**prior, "generation": str(uuid.uuid4())}  # An older writer.
        db.commit()
        assert events._stored_history_count(events.attention_metadata(db)) is None
        assert events.list_camera_events(db, 1)["total"] == 2
        assert events.mark_read(db, 1, [current]) == 1
        assert events._stored_history_count(events.attention_metadata(db)) == 2


@pytest.mark.parametrize("path,payload", [
    ("delete", {"ids": []}), ("delete", {"ids": [str(uuid.uuid4())]*201}),
    ("delete", {"ids": ["not-a-uuid"]}), ("delete", {"ids": [str(uuid.uuid4())], "all": True}),
    ("delete-all", {}), ("delete-all", {"through": "invalid"}),
    ("delete-all", {"through": "2026-11-13T12:00:00Z|"+str(uuid.uuid4())}),
    ("delete-all", {"through": "2026-11-13T12:00:00|"+str(uuid.uuid4()), "ids": []}),
])
def test_invalid_scope_never_changes_history(api, path, payload):
    client, factory, _, _ = api
    administrator(factory)
    assert client.post("/camera-events/"+path, json=payload).status_code == 422
    assert client.get("/camera-events").json()["total"] == 1


def test_failed_transaction_reports_no_false_success_and_restores_events(api, monkeypatch):
    from app.services import audit_log
    client, factory, identifier, _ = api
    administrator(factory)
    client.post("/camera-events/read", json={"ids": [identifier]})
    monkeypatch.setattr(audit_log, "create_event", lambda **kwargs: None)
    with pytest.raises(RuntimeError, match="camera_event_delete_audit_failed"):
        client.post("/camera-events/delete", json={"ids": [identifier]})
    snapshot = client.get("/camera-events").json()
    assert snapshot["total"] == 1 and snapshot["items"][0]["read"] is True
