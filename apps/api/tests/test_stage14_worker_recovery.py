import contextlib
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.services import archive_migration as migration


@pytest.mark.parametrize("failure", ["acquire", "work", "release"])
def test_worker_survives_database_failures_and_returns_to_work(monkeypatch, failure):
    class Stop:
        stopped = False
        def wait(self, delay):
            delays.append(delay)
            assert len(delays) < 20, "worker never returned to useful work"
            return self.stopped
    stop, delays = Stop(), []
    monkeypatch.setattr(migration, "_worker_stop", stop)
    monkeypatch.setattr(migration, "wait_for_work", lambda _wake, stop, delay: (stop.wait(delay), False))
    monkeypatch.setattr(migration, "SessionLocal", lambda: contextlib.nullcontext(Mock()))
    acquired, worked, released = [], [], []
    def acquire(*args, **kwargs):
        acquired.append(1)
        if failure == "acquire" and len(acquired) == 1:
            raise ConnectionError("test outage")
        return object()
    def work(*args):
        worked.append(1)
        if failure == "work" and len(worked) == 1:
            raise ConnectionError("test outage")
        if failure != "release" or len(worked) > 1:
            stop.stopped = True
        return True
    def release(*args):
        released.append(1)
        if failure == "release" and len(released) == 1:
            raise ConnectionError("test outage")
    monkeypatch.setattr(migration, "acquire_worker_lease", acquire)
    monkeypatch.setattr(migration, "release_worker_lease", release)
    monkeypatch.setattr(migration, "_WorkerLeaseHeartbeat", lambda handle: Mock(unsafe=True))
    monkeypatch.setattr(migration, "_migration_worker_work_due", lambda *args, **kwargs: True)
    monkeypatch.setattr(migration, "_unlogged_terminal_migration", lambda *args: (None, None))
    monkeypatch.setattr(migration, "_prepare_one_plan", work)
    monkeypatch.setitem(sys.modules, "app.services.archive_root_removal", SimpleNamespace(
        process_one_removal=lambda *args: False,
    ))
    for name in ["_expire_one_ready_plan", "_queue_one_camera_move", "_run_one_operation"]:
        monkeypatch.setattr(migration, name, lambda *args: False)
    migration._worker_loop()
    assert len(acquired) == 2
    assert worked
    assert max(delays) <= 30
    if failure != "release":
        assert max(delays) >= max(migration.WORKER_POLL_SECONDS, 2)
