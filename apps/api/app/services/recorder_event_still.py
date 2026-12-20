"""Read a finite, timestamped video window from Recorder, never a camera URL."""
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import socket
import stat


MAX_CLIP = 8 * 1024 * 1024


@dataclass(frozen=True)
class RecorderWindow:
    format: str
    lower: float
    upper: float
    data: bytes


def event_window(previews, camera, occurred, *, after=False, timeout=.45, trace=None):
    base = Path(previews) / ".ai-events" / ".photo"
    path = base / "recorder.sock"
    keys = {}
    for role in ("main", "sub"):
        url = getattr(camera, f"rtsp_{role}_url", None)
        if url:
            identity = "\0".join((str(camera.id), role, (camera.rtsp_transport or "tcp").lower(), url))
            keys[role] = hashlib.sha256(identity.encode()).hexdigest()
    if not keys:
        return None, False
    active = False
    try:
        directory, endpoint = base.lstat(), path.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_mode & 0o077 or not stat.S_ISSOCK(endpoint.st_mode):
            return None, False
        active = True  # A busy/broken broker is not permission to open another connection.
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            peer.settimeout(timeout)
            peer.connect(str(path))
            peer.sendall(json.dumps({"camera": camera.id, "at": occurred.timestamp(), "keys": keys, "after": after},
                                    separators=(",", ":")).encode() + b"\n")
            with peer.makefile("rb") as stream:
                header = stream.readline(257)
                if not header.endswith(b"\n") or len(header) > 256:
                    return None, active
                metadata = json.loads(header)
                if trace is not None:
                    for key in ("first_ms", "last_ms", "tail"):
                        trace.pop(key, None)
                        if type(metadata.get(key)) is int:
                            trace[key] = metadata[key]
                if "active" in metadata:
                    return None, metadata["active"] is not False
                fmt, start, end, size = (metadata[k] for k in ("format", "lower", "upper", "size"))
                if (fmt not in {"matroska", "nut"} or type(size) is not int or not 0 < size <= MAX_CLIP
                        or not all(type(v) in (float, int) and math.isfinite(v) for v in (start, end))
                        or not -1 <= start <= 43200 or not 0 < end - start <= 4.5):
                    return None, active
                data = stream.read(size)
                if len(data) == size:
                    return RecorderWindow(fmt, start, end, data), True
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return None, active
