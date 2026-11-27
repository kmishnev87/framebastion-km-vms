"""Viewer leases. All access is serialized by StreamManager.lock."""
from dataclasses import dataclass


def stream_key(camera_id, stream):
    return int(camera_id), str(stream or "main").lower()


@dataclass
class ViewerSession:
    id: str
    camera_id: int
    stream: str
    created_at: float
    last_seen: float


class ViewerRegistry:
    def __init__(self):
        self.sessions = {}
        self.by_stream = {}

    def add(self, viewer):
        if viewer.id in self.sessions:
            self.pop(viewer.id)
        self.sessions[viewer.id] = viewer
        self.by_stream.setdefault(stream_key(viewer.camera_id, viewer.stream), {})[viewer.id] = viewer

    def pop(self, viewer_id, default=None):
        viewer = self.sessions.pop(viewer_id, None)
        if viewer is None:
            return default
        key = stream_key(viewer.camera_id, viewer.stream)
        group = self.by_stream[key]
        group.pop(viewer_id, None)
        if not group:
            self.by_stream.pop(key, None)
        return viewer

    def get(self, viewer_id):
        return self.sessions.get(viewer_id)

    def clear(self):
        self.sessions.clear()
        self.by_stream.clear()

    def count(self, camera_id, stream):
        return len(self.by_stream.get(stream_key(camera_id, stream), ()))

    def details(self, camera_id, stream, now):
        key = stream_key(camera_id, stream)
        return [
            {"id": viewer.id, "created_at": viewer.created_at,
             "last_heartbeat": viewer.last_seen,
             "age_seconds": round(now - viewer.created_at, 2),
             "idle_seconds": round(now - viewer.last_seen, 2)}
            for viewer in self.by_stream.get(key, {}).values()
        ]

    def expire(self, now, ttl, keys=None):
        expired = []
        sessions = (list(self.sessions.values()) if keys is None else
                    [viewer for key in keys for viewer in self.by_stream.get(key, {}).values()])
        for viewer in sessions:
            if now - viewer.last_seen > ttl:
                expired.append(viewer)
                self.pop(viewer.id)
        return expired

    def remove_stream(self, camera_id, stream):
        key = stream_key(camera_id, stream)
        for viewer_id in self.by_stream.pop(key, {}):
            self.sessions.pop(viewer_id, None)
