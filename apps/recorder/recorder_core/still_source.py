"""Private, bounded reads of video the Recorder has already received."""
from __future__ import annotations

from collections import OrderedDict, deque
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import socketserver
import stat
import sys
import threading

from recorder_core.capture_clock import CaptureClock

MAX_CLIP = 8 * 1024 * 1024
PRIORITY_FEED = 0
PRIORITY_RELAY = 1
AFTER_SECONDS = 4.0
MATCH_SECONDS = .600  # Forward PTS tolerance, not a wait or RTSP timeout.
RELAY_SECONDS = 8.0
RELAY_BYTES = 48 * 1024 * 1024


def source_key(camera, role, url, transport):
    return hashlib.sha256("\0".join((str(camera), role, transport.lower(), url)).encode()).hexdigest()


@dataclass(frozen=True)
class Window:
    format: str
    lower: float
    upper: float
    data: bytes


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(.75)
        try:
            line = self.rfile.readline(1025)
            if len(line) > 1024 or not line.endswith(b"\n"):
                return
            request = json.loads(line)
            camera, at, keys = request["camera"], request["at"], request["keys"]
            if (type(camera) is not int or not 1 <= camera <= 2**31 - 1
                    or type(at) not in (int, float) or not 0 < at < 4_102_444_800
                    or not isinstance(keys, dict) or not 1 <= len(keys) <= 2
                    or any(role not in {"main", "sub"} or not isinstance(key, str) or len(key) != 64
                           for role, key in keys.items())):
                return
            after = request.get("after") is True
            trace = {}
            window, active = self.server.lookup(camera, at, keys, after=after, trace=trace)
            if window is None:
                self.wfile.write(json.dumps({"active": active, **trace}, separators=(",", ":")).encode() + b"\n")
            elif 0 < len(window.data) <= MAX_CLIP:
                self.wfile.write(json.dumps({"format": window.format, "lower": window.lower,
                    "upper": window.upper, "size": len(window.data), **trace}, separators=(",", ":")).encode() + b"\n")
                self.wfile.write(window.data)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            pass


_UnixServer = getattr(socketserver, "UnixStreamServer", socketserver.TCPServer)


class _Server(socketserver.ThreadingMixIn, _UnixServer):
    daemon_threads = True
    request_queue_size = 8

    def __init__(self, base):
        import fcntl

        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = base.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise OSError("still source directory is not private")
        path = base / "recorder.sock"
        self.owner = os.open(base / "recorder.lock", os.O_CREAT | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with suppress(FileNotFoundError):
                if not stat.S_ISSOCK(path.lstat().st_mode):
                    raise OSError("still source socket name is reserved")
                path.unlink()
            self.guard = threading.Lock()
            self.sources = {}
            self.slots = threading.BoundedSemaphore(4)
            super().__init__(str(path), _Handler)
            path.chmod(0o600)
        except BaseException:
            os.close(self.owner)
            raise

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        pass  # The photo side channel must not expose transport details.

    def lookup(self, camera, at, keys, *, after, trace=None):
        with self.guard:
            sources = [item for item in self.sources.get(camera, {}).values()
                       if keys.get(item[0]) == item[1]]
        for permit_after in (False, True) if after else (False,):
            for _role, _key, _priority, read in sorted(sources, key=lambda item: item[2]):
                try:
                    if trace is not None:
                        trace.clear()
                    if (window := read(at, after=permit_after, trace=trace)) is not None:
                        return window, True
                except Exception:
                    continue  # Refuse evidence, never stop the Recorder.
        return None, bool(sources)


_lock = threading.Lock()
_server = None


def register(root, camera, role, url, transport, priority, read):
    """Return a close callback; identical roles from different generations cannot evict each other."""
    global _server
    if sys.platform != "linux" or not root or role not in {"main", "sub"} or not url:
        return lambda: None
    try:
        with _lock:
            if _server is None:
                server = _Server(Path(root) / ".photo")
                threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .5},
                                 name="recorder-event-stills", daemon=True).start()
                _server = server
            server = _server
        token = object()
        with server.guard:
            server.sources.setdefault(int(camera), {})[token] = (role, source_key(camera, role, url, transport), priority, read)
    except (OSError, ValueError, RuntimeError):
        return lambda: None

    def unregister():
        with server.guard:
            current = server.sources.get(int(camera), {})
            current.pop(token, None)
            if not current:
                server.sources.pop(int(camera), None)

    return unregister


class RelayHistory:
    """Only compressed clusters. Per-source and global byte caps protect the writer."""
    guard = threading.Lock()
    order = OrderedDict()
    total = 0

    def __init__(self):
        self.parts = deque()
        self.size = 0
        self.anchor = None
        self.clock = CaptureClock()
        self.last = None
        self.header = None

    @classmethod
    def _drop(cls, source):
        _, _, data, key = source.parts.popleft()
        source.size -= len(data)
        cls.total -= len(data)
        cls.order.pop(key, None)

    def add(self, header, media, tail, data, now, monotonic=None):
        if not (math.isfinite(media) and math.isfinite(tail) and 0 <= tail - media <= 2):
            return
        with self.guard:
            old = self.last
            # A mux reset or implausible wall/media discontinuity invalidates old timestamps.
            observed = now if monotonic is None else monotonic
            if old and (media < old[0] or media - old[0] > 4 or abs((observed - old[1]) - (tail - old[2])) > 2):
                while self.parts:
                    self._drop(self)
                self.clock = CaptureClock()
            self.last, self.header = (media, observed, tail), header
            self.clock.observe(tail, observed, now, boundary=True)
            if self.anchor is not None and abs(self.anchor - self.clock.offset) >= 1:
                # Do not translate clusters from before an uncertain clock
                # discontinuity to a new scene on the time line.
                while self.parts:
                    self._drop(self)
            self.anchor = self.clock.offset
            key = object()
            self.parts.append((media, tail, data, key))
            self.size += len(data)
            RelayHistory.total += len(data)
            self.order[key] = self
            while self.parts and (self.size > MAX_CLIP // 2 or media - self.parts[0][0] > RELAY_SECONDS):
                self._drop(self)
            while RelayHistory.total > RELAY_BYTES:
                self._drop(next(iter(self.order.values())))

    def read(self, at, *, after=False, trace=None):
        with self.guard:
            if not self.parts or self.anchor is None:
                return None
            offset = at - self.anchor
            floor, ceiling = self.parts[0][0], max(item[1] for item in self.parts)
            if trace is not None:
                trace.update(first_ms=round((floor - offset) * 1000), last_ms=round((ceiling - offset) * 1000))
            if offset > ceiling or offset < floor and (not after or floor - offset > AFTER_SECONDS):
                return None
            chunks, header = tuple(item[2] for item in self.parts), self.header
        lower = max(floor, offset)
        upper = max(lower + MATCH_SECONDS, offset + AFTER_SECONDS) if after else lower + MATCH_SECONDS
        return Window("matroska", lower, upper, b"".join((header, *chunks)))

    def close(self):
        with self.guard:
            while self.parts:
                self._drop(self)
