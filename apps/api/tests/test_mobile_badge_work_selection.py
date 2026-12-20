import json
from datetime import timedelta

from sqlalchemy import event as sql_event
from sqlalchemy.orm import Session, sessionmaker

from app.core.security import encrypt_text
from app.models import AuditEvent, User
from app.models.workspace_layout import UserWorkspaceLayout
from app.services import camera_events as events, mobile_badges as badges
from app.services import mobile_push as push, mobile_push_store as store, mobile_push_worker as worker
from app.services.mobile_push_transport import PushDeliveryError
from test_stage14_history_large_totals_postgres import history_database, pytestmark


def save(db, identifier, now, version, **options):
    envelope = UserWorkspaceLayout(id=identifier, user_id=1, workspace_key=store.PREFIX + f"fixture-{identifier}", layout_version=1)
    defaults = dict(label="Fixture", revision=1, configuration_hash="test",
        subscription_encrypted=encrypt_text(json.dumps({"endpoint": "fixture-only"})),
        enabled=False, registered_at=now, cursor_at=now, cursor_id=push.ZERO_ID, badge_enabled=True,
        badge_epoch=version["epoch"], badge_revision=version["revision"], badge_count=version["count"])
    device = store.Device(row=envelope, **{**defaults, **options})
    device.save()
    db.add(envelope)


def setup(db):
    db.add(User(id=1, username="fixture", password_hash="fixture-only", is_active=True, role="operator"))
    db.commit()
    version = badges.snapshot(db, 1)
    db.commit()
    return version


def test_sixteen_current_widget_routes_do_not_acquire_even_if_checked_directly(history_database):
    factory = sessionmaker(bind=history_database, expire_on_commit=False)
    now = events.now_utc()
    with factory() as db:
        version = setup(db)
        for identifier in range(1, 17):
            save(db, identifier, now, version)
        db.commit()
    queries, delivered = [], []
    sql_event.listen(history_database, "before_cursor_execute", lambda _c, _cu, sql, *_: queries.append(sql))
    with factory() as db:
        assert worker._due_work(db, now) == ([], [])
    assert len(queries) == 2
    assert all("subscription_encrypted" not in query for query in queries)
    for identifier in range(1, 17):
        assert not badges.deliver_one(factory, identifier, "test", sender=lambda *args: delivered.append(args))
    assert not delivered
    assert not any("storage_worker_leases" in query.lower() for query in queries)


def test_badges_due_retries_epoch_change_cleanup_and_ordinary_events_are_independent(history_database):
    now = events.now_utc()
    soon = now + timedelta(minutes=3)
    later = now + timedelta(minutes=6)
    factory = sessionmaker(bind=history_database, expire_on_commit=False)
    with factory() as db:
        version = setup(db)
        save(db, 1, now, version, badge_retry_at=later)  # Already synchronized: no timer.
        save(db, 2, now, version, badge_revision=0, badge_count=1, badge_retry_at=now-timedelta(seconds=1))
        save(db, 3, now, version, badge_revision=0, badge_retry_at=soon)
        save(db, 4, now, version, badge_epoch="previous-epoch")
        save(db, 5, now, version, enabled=True)
        save(db, 6, now, version, enabled=True, badge_enabled=False, retry_at=now + timedelta(seconds=20))
        save(db, 7, now, version, registered_at=now-timedelta(days=push.REGISTRATION_DAYS+1))
        db.commit()
        assert worker._due_work(db, now) == ([(2, False, True), (4, False, True), (5, True, False),
                                             (7, False, True)], [soon, now + timedelta(seconds=20)])
    delivered = []
    def send(_subscription, value):
        delivered.append(json.loads(value))
    for identifier in (2, 4, 7):
        assert badges.deliver_one(factory, identifier, "test", sender=send)
    assert delivered == [version, version]
    with factory() as db:
        assert not store.get(db, 7).badge_enabled
        assert worker._due_work(db, now) == ([(5, True, False)], [soon, now + timedelta(seconds=20)])


def test_failure_is_deferred_and_registration_switch_wins_over_old_result(history_database):
    now = events.now_utc()
    factory = sessionmaker(bind=history_database, expire_on_commit=False)
    with factory() as db:
        version = setup(db)
        save(db, 1, now, version, badge_revision=0, badge_count=100)
        db.commit()

    def fail(*_):
        raise PushDeliveryError("fixture-delivery-unavailable")
    assert badges.deliver_one(factory, 1, "test", sender=fail)
    with factory() as db:
        saved = store.get(db, 1, lock=True)
        assert saved.badge_failures == 1 and saved.badge_retry_at > now
        assert worker._due_work(db, now) == ([], [saved.badge_retry_at])
        saved.badge_retry_at = now
        saved.save()
        db.commit()

    def rotate(_subscription, value):
        assert json.loads(value) == version
        # Delivery must not keep a lock on the device while waiting for HTTPS.
        with factory() as db:
            row = store.get(db, 1, lock=True)
            row.revision += 1
            row.badge_epoch, row.badge_revision, row.badge_count = None, -1, None
            row.badge_retry_at = None
            row.save()
            db.commit()
    assert badges.deliver_one(factory, 1, "test", sender=rotate)
    with factory() as db:
        row = store.get(db, 1)
        assert row.revision == 2 and row.badge_epoch is None
        assert worker._due_work(db, events.now_utc()) == ([(1, False, True)], [])


def test_event_page_exposes_count_and_epoch_from_same_statement_even_on_commit_race(history_database, monkeypatch):
    factory = sessionmaker(bind=history_database)
    with factory() as db:
        first = setup(db)
        original = events._known_unread
        def interleave(session):
            loaded = original(session)
            assert loaded[1] == 0
            with factory() as writer:
                writer.add(AuditEvent(id="committed-after-summary", category=events.CATEGORY, event_type="camera.motion",
                    severity="info", message_ru="", message_en="", event_metadata={}))
                events.touch_attention(writer, unread_delta=1)
                writer.commit()
            return loaded
        with monkeypatch.context() as patch:
            patch.setattr(events, "_known_unread", interleave)
            page = events.list_camera_events(db, 1, limit=1)
        assert page["unread_count"] == page["unread_badge"]["count"] == 1
        assert page["unread_badge"] == badges.snapshot(db, 1)
        assert page["unread_badge"]["revision"] == first["revision"] + 1
