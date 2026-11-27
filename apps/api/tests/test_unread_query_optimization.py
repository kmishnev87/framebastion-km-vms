from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

from sqlalchemy import func, insert, text
from sqlalchemy.orm import Session

from app.models.audit_event import AuditEvent
from app.models.user import User
from app.models.workspace_layout import UserWorkspaceLayout
from app.services import camera_events as events, mobile_badges
from test_stage14_history_large_totals_postgres import history_database


def test_postgres_counts_deduplicate_old_personal_marks_when_upgraded(history_database):
    with Session(history_database) as db:
        now = datetime(2026, 11, 24, 11)
        db.add_all([User(id=i, username=f"countable-{i}", password_hash="test-only", is_active=True, role=role)
                    for i, role in enumerate(["owner", "operator", "viewer", "viewer"], 1)])
        records = [{"id": f"synthetic-event-{i}", "category": events.CATEGORY,
                    "created_at": now + timedelta(seconds=i), "event_type": "camera.motion",
                    "severity": "info", "message_ru": "", "message_en": "",
                    "event_metadata": {"ai_notify": False} if i > 2880 else {}}
                   for i in range(3000)]
        markers = [{"id": f"synthetic-read-{user}-{i}", "category": events.READ_CATEGORY,
                    "actor_user_id": user, "target_id": f"synthetic-event-{i}", "created_at": now,
                    "event_type": "camera_event.read", "severity": "info", "message_ru": "", "message_en": "",
                    "event_metadata": {}}
                   for user in range(1, 4) for i in range(2400)]
        db.execute(insert(AuditEvent), records + markers)
        db.commit()
        events.initialize_attention(db)
        db.commit()
        db.execute(text("ANALYZE audit_events"))
        baseline = events.event_query(db).filter(~events.read_expression(1))
        current = events.unread_query(events.event_query(db), 1)
        assert baseline.count() == current.count() == 481
        assert events.unread_count(db, 4) == 481
        assert db.query(AuditEvent).filter_by(event_type=events.SHARED_ACK).count() == 2400
        for name, query in (("shared-exists", baseline), ("shared-join", current)):
            statement = query.with_entities(func.count(AuditEvent.id)).statement
            sql = statement.compile(dialect=history_database.dialect, compile_kwargs={"literal_binds": True})
            measured = db.execute(text(f"EXPLAIN (ANALYZE, FORMAT JSON) {sql}")).scalar_one()[0]
            print(f"unread {name}: {measured['Execution Time']:.3f} ms")


def test_shared_durable_count_has_no_archive_scan_after_acknowledgement(history_database, monkeypatch):
    with Session(history_database) as db:
        db.add_all([User(id=i, username=f"web-only-{i}", password_hash="test-only", is_active=True, role=role)
                    for i, role in enumerate(["operator", "viewer"], 1)])
        db.add(AuditEvent(id="synthetic-countable", category=events.CATEGORY, event_type="camera.motion",
                          severity="info", message_ru="", message_en="", event_metadata={}))
        events.initialize_attention(db)
        db.commit()
    original = events._unread_scalar
    calls = []
    monkeypatch.setattr(events, "_unread_scalar", lambda db: calls.append("count") or original(db))
    with Session(history_database) as db, Session(history_database) as other:
        assert not db.query(UserWorkspaceLayout).count()
        for session, user in [(db, 1), (other, 2), (db, 1), (other, 2)]:
            assert events.updates_summary(session, user, {})["unread_count"] == 1
        assert not calls
        events.mark_read(db, 1, ["synthetic-countable"])
        assert events.updates_summary(other, 2, {})["unread_count"] == events.unread_count(db, 1, cached=True) == 0
        assert not calls
        assert mobile_badges.snapshot(db, 1) == mobile_badges.snapshot(other, 2)
        assert not calls
        assert not db.query(UserWorkspaceLayout).count()


def test_count_follows_insert_bulk_read_delete_expiry_and_rollback_without_recount(history_database, monkeypatch):
    from app.services import camera_event_selections as selections
    now = events.now_utc()

    def row(identifier, *, at=now, metadata=None):
        return AuditEvent(id=identifier, category=events.CATEGORY, event_type="camera.motion", severity="info",
            message_ru="", message_en="", created_at=at, event_metadata=metadata or {})

    calls = []
    original = events._unread_scalar
    with Session(history_database) as db:
        db.add(User(id=11, username="owner-counter", password_hash="fixture-only", is_active=True, role="owner"))
        db.execute(insert(AuditEvent), [
            dict(id=f"many-{i}", created_at=now, category=events.CATEGORY, event_type="camera.motion",
                 severity="info", message_ru="", message_en="", event_metadata={}) for i in range(30_000)
        ])
        db.add(row("hidden-ai", metadata={"ai_notify": False}))
        db.add(row("expired", at=now-timedelta(days=31)))
        events.initialize_attention(db)
        db.commit()
        monkeypatch.setattr(events, "_unread_scalar", lambda db: calls.append("full") or original(db))
        assert events.shared_unread_snapshot(db)[1] == 30_001
        db.add(row("new"))
        events.touch_attention(db, unread_delta=1)
        db.commit()
        assert events.shared_unread_snapshot(db)[1] == 30_002
        db.add(row("must-rollback"))
        events.touch_attention(db, unread_delta=1)
        assert events.shared_unread_snapshot(db)[1] == 30_003
        db.rollback()
        assert events.shared_unread_snapshot(db)[1] == 30_002
        events.mark_read(db, 11, ["new", "new", "hidden-ai"])
        assert events.shared_unread_snapshot(db)[1] == 30_001
        frozen = selections.create(db, 11, (now, "many-10"), {"unread": True})
        marked = selections.apply(db, 11, frozen["id"])
        assert marked == 4  # the older row plus many-0, many-1 and many-10
        assert events.shared_unread_snapshot(db)[1] == 30_001 - marked
        assert events.delete_camera_events(db, ids=["many-11", "new"]) == 2
        assert events.shared_unread_snapshot(db)[1] == 30_000 - marked
        assert events.cleanup_history(db) == 1  # expired was already read
        assert events.shared_unread_snapshot(db)[1] == events.unread_count(db) == 30_000 - marked
        assert calls == []


def test_rollback_binary_cannot_make_old_count_look_current(history_database):
    with Session(history_database) as db:
        events.initialize_attention(db)
        db.commit()
        state = db.get(AuditEvent, events.ATTENTION_STATE_ID)
        db.add(AuditEvent(id="old-app-event", category=events.CATEGORY, event_type="camera.motion",
             severity="info", created_at=events.now_utc(), message_ru="", message_en="", event_metadata={}))
        # A prior build advances the general generation but does not know the
        # count-generation witness. The next reader must not use its old total.
        state.event_metadata = {**state.event_metadata, "generation": "old-app-generation"}
        db.commit()
        assert events.shared_unread_snapshot(db)[1] == 1
        events.initialize_attention(db, reconcile=True)
        db.commit()
        repaired = db.get(AuditEvent, events.ATTENTION_STATE_ID).event_metadata
        assert repaired["generation"] == repaired["unread_generation"] and repaired["unread_count"] == 1


def test_concurrent_inserts_advance_count_and_revision_without_lost_updates(history_database):
    with Session(history_database) as db:
        events.initialize_attention(db)
        db.commit()
        baseline, count = events.shared_unread_snapshot(db)
        assert count == 0

    ready = Barrier(2, timeout=5)

    def insert_event(identifier):
        with Session(history_database) as db:
            db.add(AuditEvent(id=identifier, category=events.CATEGORY, event_type="camera.motion",
                severity="info", message_ru="", message_en="", event_metadata={}))
            db.flush()
            ready.wait()
            events.touch_attention(db, unread_delta=1)
            db.commit()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(insert_event, ("parallel-1", "parallel-2"))) == [None, None]
    with Session(history_database) as db:
        state, count = events.shared_unread_snapshot(db)
        assert count == events.unread_count(db) == 2
        assert state["revision"] == baseline["revision"] + 2


def test_legacy_upgrade_promotes_only_explicit_marks_from_authorized_roles(history_database):
    now = datetime(2026, 11, 24, 11)
    with Session(history_database) as db:
        db.add_all([User(id=i, username=f"legacy-{i}", password_hash="test-only", is_active=True, role=role)
                    for i, role in enumerate(["owner", "operator", "viewer"], 1)])
        targets = ["operator-marked", "automatic-only", "observer-only", "owner-marked"]
        db.add_all([AuditEvent(id=target, category=events.CATEGORY, event_type="camera.motion",
                              severity="info", message_ru="", message_en="", created_at=now, event_metadata={})
                    for target in targets])
        source = [("operator-marked", 3, False), ("operator-marked", 2, False), ("operator-marked", 1, False),
                  ("automatic-only", 1, True), ("observer-only", 3, False), ("owner-marked", 1, False)]
        db.add_all([AuditEvent(id=f"legacy-{i}", category=events.READ_CATEGORY, event_type="camera_event.read",
                              severity="info", message_ru="", message_en="", target_id=target, actor_user_id=actor,
                              created_at=now + timedelta(seconds=i), event_metadata={"automatic": True} if auto else {})
                    for i, (target, actor, auto) in enumerate(source)])
        db.commit()
        events.initialize_attention(db)
        db.commit()
        old = mobile_badges.snapshot(db, 3)
        db.commit()
    with Session(history_database) as db:
        events.initialize_attention(db)
        db.commit()
        assert mobile_badges.snapshot(db, 1) == old and old["count"] == 2
        assert events.marked_read_ids(db, 3, targets) == {"operator-marked", "owner-marked"}
        assert events.automatic_read_ids(db, 1, targets) == {"automatic-only"}
        canonical = db.query(AuditEvent).filter_by(event_type=events.SHARED_ACK).all()
        assert {row.target_id: row.actor_user_id for row in canonical} == {"operator-marked": 2, "owner-marked": 1}
        assert db.query(AuditEvent).filter_by(event_type="camera_event.read").count() == len(source)

        # A temporarily rolled-back binary can still write explicit marks.
        db.add(AuditEvent(id="legacy-after-rollback", category=events.READ_CATEGORY,
                          event_type="camera_event.read", severity="info", message_ru="", message_en="",
                          target_id="automatic-only", actor_user_id=2, created_at=now, event_metadata={}))
        db.commit()
        events.initialize_attention(db, reconcile=True)
        db.commit()
        current = mobile_badges.snapshot(db, 3)
        assert current["epoch"] == old["epoch"] and current["revision"] == old["revision"] + 1
        assert current["count"] == 1
        assert events.marked_read_ids(db, 3, targets) == {"operator-marked", "owner-marked", "automatic-only"}
        assert events.automatic_read_ids(db, 1, targets) == {"automatic-only"}


def test_personal_updates_do_not_wake_the_other_users(monkeypatch):
    wakeups = []
    listener = SimpleNamespace(call_soon_threadsafe=lambda callback, *args: callback(*args))
    monkeypatch.setattr(events, "_listeners", {"a": (1, listener, SimpleNamespace(mark=lambda _: wakeups.append(1)), False),
                                               "b": (2, listener, SimpleNamespace(mark=lambda _: wakeups.append(2)), False)})
    events.notify_change(2)
    assert wakeups == [2]
    events.notify_change()
    assert wakeups == [2, 1, 2]
