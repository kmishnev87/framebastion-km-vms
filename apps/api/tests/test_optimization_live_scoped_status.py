import time

from app.services.live_engine.manager import StreamManager
from app.services.live_engine.viewers import ViewerRegistry, ViewerSession


def test_hls_rejects_replaced_source_and_closing_process():
    from types import SimpleNamespace
    manager = StreamManager()
    camera = SimpleNamespace(id=12, rtsp_main_url="new")
    instance = manager._get_stream_locked(12, "main")
    instance.proc = SimpleNamespace(poll=lambda: None)
    instance.camera_source = SimpleNamespace(rtsp_main_url="old")
    assert not manager.owns_hls(camera, "main")
    instance.camera_source = SimpleNamespace(rtsp_main_url="new")
    assert manager.owns_hls(camera, "main")
    instance.start_cancelled.set()
    assert not manager.owns_hls(camera, "main")


def test_wall_status_checks_only_queried_stream_but_background_is_global(monkeypatch):
    manager = StreamManager()
    inspected = []
    for camera in range(1, 17):
        instance = manager._get_stream_locked(camera, "main")
        monkeypatch.setattr(instance, "maintain_startup", lambda camera=camera: inspected.append(camera))
    for camera in range(1, 17):
        assert [item["camera_id"] for item in manager.status(camera_id=camera, stream="main")] == [camera]
    assert inspected == list(range(1, 17))
    inspected.clear()
    manager.cleanup()
    assert inspected == list(range(1, 17))


def test_targeted_expiry_does_not_visit_the_rest_and_preserves_heartbeats():
    viewers = ViewerRegistry()
    now = time.time()
    viewers.add(ViewerSession("expired", 1, "main", now - 90, now - 50))
    viewers.add(ViewerSession("active", 1, "main", now - 90, now - 1))
    viewers.add(ViewerSession("other", 2, "main", now - 90, now - 50))
    assert [viewer.id for viewer in viewers.expire(now, 30, keys=((1, "main"),))] == ["expired"]
    assert viewers.count(1, "main") == 1
    assert [item["id"] for item in viewers.details(1, "main", now)] == ["active"]
    assert viewers.get("other") is not None
    assert [viewer.id for viewer in viewers.expire(now, 30)] == ["other"]
    assert viewers.pop("active").id == "active"
    assert viewers.sessions == viewers.by_stream == {}
