from fastapi import Header
from fastapi.testclient import TestClient

from app.models.audit_event import AuditEvent
from app.models.user import User
from app.routers.deps import get_current_user
from app.services import camera_events as events
from test_camera_event_selections_stage16 import choose, seed
from test_camera_events_api_stage172 import api


def test_operator_acknowledges_for_every_session_but_observer_is_read_only(api):
    operator, factory, original, application = api
    with factory() as db:
        db.add(User(id=2, username="observer", password_hash="test-only", role="viewer", is_active=True))
        db.commit()

    # Independent clients, signed in as different roles. Only the normal
    # session lookup is mocked; routes use the real permission guards.
    def session_user(x_test_user: int = Header(1)):
        with factory() as db:
            return db.get(User, x_test_user)

    application.dependency_overrides[get_current_user] = session_user
    expected_persons = seed(factory, 3, kind="person")
    off_camera = seed(factory, 1, camera="2", kind="person")[0]
    with TestClient(application, headers={"X-Test-User": "2"}) as observer:
        scope = {"camera_id": 1, "kind": "person", "unread": True}
        before = observer.get("/camera-events", params=scope).json()
        assert {item["id"] for item in before["items"]} == set(expected_persons)
        assert before["total"] == 3 and before["unread_count"] == 5
        assert observer.get(f"/camera-events/{original}/target?mode=live").status_code == 200

        own_selection, _ = choose(observer, kind="person", unread=True)
        for path, payload in [
            ("/camera-events/read", {"ids": [original]}),
            ("/camera-events/read-all", {"through": before["read_cursor"]}),
            (f'/camera-events/selections/{own_selection["id"]}/read', {}),
        ]:
            assert observer.post(path, json=payload).status_code == 403
        assert observer.put("/camera-events/preferences", json={"notifications": False}).status_code == 200
        assert operator.get("/camera-events").json()["unread_count"] == 5

        for _ in range(2):
            result = operator.post("/camera-events/read", json={"ids": [original]})
            assert result.status_code == 200 and result.json()["marked"] == 1
        after_one = observer.get("/camera-events", params=scope).json()
        assert after_one["total"] == 3 and after_one["unread_count"] == 4
        received = observer.get("/camera-events/updates", params={"wait": 0}).json()
        assert received["unread_count"] == 4 and received["preferences"]["notifications"] is False

        selection, _ = choose(operator, kind="person", unread=True)
        later = seed(factory, 1, kind="person", seconds=1)[0]
        # Synthetic ORM insert; ordinary event ingestion advances the
        # revision in its own transaction.
        with factory() as db:
            events.touch_attention(db)
            db.commit()
        excluded = expected_persons[-1]
        result = operator.post(f'/camera-events/selections/{selection["id"]}/read', json={"excluded_ids": [excluded]})
        assert result.status_code == 200 and result.json()["marked"] == 2
        remaining = observer.get("/camera-events", params={"unread": True}).json()
        assert remaining["total"] == remaining["unread_count"] == 3
        assert {item["id"] for item in remaining["items"]} == {excluded, later, off_camera}
        shared = observer.get("/camera-events", params={"kind": "motion"}).json()
        assert [(item["id"], item["read"]) for item in shared["items"]] == [(original, True)]
        assert operator.get("/camera-events").json()["unread_count"] == shared["unread_count"] == 3

    with factory() as db:
        acknowledgements = db.query(AuditEvent).filter_by(category=events.READ_CATEGORY, event_type=events.SHARED_ACK).all()
        assert len(acknowledgements) == 3 and {row.actor_user_id for row in acknowledgements} == {1}
