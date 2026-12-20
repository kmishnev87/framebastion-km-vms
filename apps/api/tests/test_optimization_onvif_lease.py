from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.models import Camera
from app.models.storage_operation import StorageWorkerLease
from app.services import camera_events_worker as worker
from app.services.storage_operations_foundation import (
    StorageOperationLeaseLost, acquire_worker_lease, check_worker_lease, database_now,
)
from test_stage14_history_large_totals_postgres import history_database


def test_live_lease_is_updated_only_when_near_expiry_and_late_writes_cannot_win(history_database, monkeypatch):
    engine = history_database
    key = "camera_events_fixture"
    with Session(engine) as db:
        owned = acquire_worker_lease(db, worker_key=key, owner_instance_id="old-fixture", lease_seconds=150)
        initial = db.get(StorageWorkerLease, key).lease_expires_at
        check_worker_lease(db, owned, renew_within=90, lease_seconds=150)
        db.commit()
        assert db.get(StorageWorkerLease, key).lease_expires_at == initial
        row = db.get(StorageWorkerLease, key)
        row.lease_expires_at = database_now(db) + timedelta(seconds=65)
        db.commit()
        check_worker_lease(db, owned, renew_within=90, lease_seconds=150)
        db.commit()
        assert (db.get(StorageWorkerLease, key).lease_expires_at - database_now(db)).total_seconds() > 140
        db.get(StorageWorkerLease, key).lease_expires_at = database_now(db) - timedelta(seconds=1)
        db.commit()
        after = acquire_worker_lease(db, worker_key=key, owner_instance_id="new-fixture", lease_seconds=150)
        assert after.fencing_token > owned.fencing_token
        receiver = worker.Receiver({"device_id": "fixture", "cameras": []})
        record = Mock()
        monkeypatch.setattr(worker, "record_signal", record)
        with pytest.raises(StorageOperationLeaseLost):
            receiver._persist_signal(db, owned, receiver.group, {}, object(), None, "generation", {})
        record.assert_not_called()


def test_many_ignored_replies_do_not_renew_or_lock_each_time(history_database, monkeypatch):
    engine = history_database
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as db:
        camera = Camera(id=19, name="Lens", storage_folder_name="lease-camera", host="camera.invalid",
                        port=80, protocol="onvif", username="fixture", password_encrypted="fixture",
                        onvif_profile_token="profile", enabled=True, events_enabled=True, status="idle",
                        recording_policy={"schema_version": 1, "revision": 1, "mode": "events", "source": "camera"})
        db.add(camera)
        db.commit()
        group = {"host": "camera.invalid", "port": 80, "username": "fixture", "password": "fixture", "onvif_path": None,
                 "device_id": "fixture", "cameras": [{"id": camera.id, "name": camera.name,
                     "events_enabled": True, "revision": worker.camera_receiving_revision(camera)}]}
        handle = acquire_worker_lease(db, worker_key="camera_events_sample_fixture", owner_instance_id="fixture", lease_seconds=150)
    captured = []

    def capture(_conn, _cursor, statement, _parameters, _ctx, _many):
        if "storage_worker_leases" in statement or "FOR UPDATE" in statement:
            captured.append(statement.lower())

    event.listen(engine, "before_cursor_execute", capture)
    try:
        clock = [0]
        receiver = worker.Receiver(group)
        monkeypatch.setattr(worker, "SessionLocal", factory)
        monkeypatch.setattr(worker, "_states", {})
        monkeypatch.setattr(worker.time, "monotonic", lambda: clock[0])
        pulse = object()
        device = SimpleNamespace(topics=lambda: [], profiles=lambda: [], subscribe=lambda: None,
                                 pull=Mock(return_value=[pulse]))
        monkeypatch.setattr(worker, "DeviceClient", lambda *_: device)
        monkeypatch.setattr(worker, "parse_notification", lambda message, received, *, frame_clock=None: None)
        monkeypatch.setattr(worker, "ignored_notification", lambda _: True)
        def advance(*_):
            clock[0] += 1
            if clock[0] == 300:
                receiver.cancel()
        monkeypatch.setattr(receiver, "_wait_between_pulls", advance)
        receiver._receive(handle)
        assert device.pull.call_count == 300
        assert not any(sql.startswith("update storage_worker_leases") for sql in captured)
        locked_leases = [sql for sql in captured if "storage_worker_leases" in sql and "for update" in sql]
        assert len(locked_leases) == 14  # two admissions, then twelve health samples
        assert worker.receiver_states()["19"]["messages_ignored"] == 300
    finally:
        event.remove(engine, "before_cursor_execute", capture)
