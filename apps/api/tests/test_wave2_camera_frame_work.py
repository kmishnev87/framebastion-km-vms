import os
import time
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import event

from app.models import AuditEvent
from app.services import ai_event_history as history, camera_events as events
from app.services.audit_log import list_events
from app.services.camera_event_frame_work import DELETE, FRAME_WORK_CATEGORY, LEGACY_LINK
from app.services.retention_automation import advance_retention_signal
from test_ai_event_stage9 import NOW, api, archive_segment, jpeg, offer  # noqa: F401


def jobs(db):
    return db.query(AuditEvent).filter(AuditEvent.category == FRAME_WORK_CATEGORY).all()


def test_capture_does_not_enqueue_link_or_search_archive(api, jpeg, monkeypatch):
    _, factory, _ = api
    def forbidden(*_args):
        pytest.fail("publication and maintenance must not look up archive segments")
    monkeypatch.setattr(history, "_link_recordings", forbidden)
    identifier, accepted = offer(api, jpeg=jpeg)
    assert accepted
    with factory() as db:
        assert jobs(db) == []
    with factory() as db:
        advance_retention_signal(db)
    with factory() as db:
        history._process_frame_jobs(db, now=NOW+timedelta(seconds=5))
        assert jobs(db) == []
        assert history.frame_path(identifier).exists()


def test_delete_rollback_cannot_unlink_evidence_and_committed_job_retries(api, jpeg, monkeypatch):
    _, factory, _ = api
    archive_segment(factory, start=NOW-timedelta(seconds=20), end=NOW+timedelta(minutes=5))
    identifier, accepted = offer(api, jpeg=jpeg)
    assert accepted
    path = history.frame_path(identifier)

    def failure(_db, **_kwargs):
        raise RuntimeError("make event transaction fail")

    with factory() as db:
        assert not jobs(db)
        with monkeypatch.context() as patch:
            patch.setattr(events, "touch_attention", failure)
            with pytest.raises(RuntimeError, match="make event transaction fail"):
                events.delete_camera_events(db, ids=[identifier])
        assert not jobs(db) and db.get(AuditEvent, identifier) is not None
        assert path.read_bytes() == jpeg
        assert events.delete_camera_events(db, ids=[identifier]) == 1
        assert [(job.event_type, job.target_id) for job in jobs(db)] == [(DELETE, identifier)]
        assert path.exists()  # File deletion is outside the event transaction.
    at = events.now_utc()
    with factory() as db, monkeypatch.context() as patch:
        def unavailable(*args, **kwargs):
            raise OSError("temporary storage failure")

        patch.setattr(history, "frame_path", lambda _: type("OfflinePath", (), {"unlink": unavailable})())
        history._process_frame_jobs(db, now=at)
        assert len(jobs(db)) == 1 and path.exists()
    with factory() as db:
        history._process_frame_jobs(db, now=at+timedelta(minutes=2))
        assert not jobs(db) and not path.exists()


def test_legacy_link_job_is_retired_without_touching_its_evidence(api, jpeg, monkeypatch):
    _, factory, _ = api
    identifier, accepted = offer(api, jpeg=jpeg)
    assert accepted

    def failure(*_args):
        pytest.fail("an obsolete job must not look up a recording")

    with factory() as db, monkeypatch.context() as patch:
        patch.setattr(history, "_link_recordings", failure)
        db.add(AuditEvent(id=str(uuid.uuid4()), category=FRAME_WORK_CATEGORY, event_type=LEGACY_LINK,
                          target_type="camera_event", target_id=identifier, severity="info", message_ru="",
                          message_en="", created_at=NOW+timedelta(hours=2), event_metadata={}))
        db.commit()
        assert not any(item.category == FRAME_WORK_CATEGORY for item in list_events(db))
        history._process_frame_jobs(db, now=NOW)
    with factory() as db:
        assert jobs(db) == []
        assert db.get(AuditEvent, identifier).event_metadata["ai_snapshot"] is True
        assert history.frame_path(identifier).read_bytes() == jpeg


def test_steady_worker_does_not_scan_retained_files_and_legacy_scan_is_bounded(api, jpeg, monkeypatch):
    _, factory, _ = api
    archive_segment(factory, start=NOW-timedelta(seconds=20), end=NOW+timedelta(minutes=5))
    existing, accepted = offer(api, jpeg=jpeg)
    assert accepted
    intact = history.frame_path(existing)
    old_time = time.time() - 3600
    orphan_paths = [history.frame_path(uuid.uuid4()) for _ in range(7)]
    for path in orphan_paths:
        path.write_bytes(jpeg)
    for path in [intact, *orphan_paths]:
        os.utime(path, (old_time, old_time))
    monkeypatch.setattr(history, "_RECONCILE_LIMIT", 3)

    with factory() as db:
        statements = []

        def track(_conn, _cursor, statement, _params, _ctx, _many):
            statements.append(statement.lower())

        bind = db.get_bind()
        event.listen(bind, "before_cursor_execute", track)
        try:
            history._process_frame_jobs(db, now=NOW)
        finally:
            event.remove(bind, "before_cursor_execute", track)
        # Snapshot recovery and housekeeping have independent quotas. An
        # idle pass reads both work lanes, never the history or media tree.
        assert len(statements) == 2
        assert all("limit" in statement and "audit_events.category =" in statement
                   and "audit_events.event_type =" in statement for statement in statements)
        reconciler = history._FrameReconciliation()
        try:
            reconciler.step(db, now=NOW, monotonic=5)
            remaining = sum(path.exists() for path in orphan_paths)
            assert 4 <= remaining <= 5
            reconciler.step(db, now=NOW, monotonic=6)
            assert sum(path.exists() for path in orphan_paths) == remaining
            reconciler.step(db, now=NOW, monotonic=50)
            reconciler.step(db, now=NOW, monotonic=95)
        finally:
            reconciler.close()
        assert intact.exists() and not any(path.exists() for path in orphan_paths)
