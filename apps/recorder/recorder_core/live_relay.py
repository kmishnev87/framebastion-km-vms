"""Optional read-only tap. The recorder's original outputs own the camera."""
from collections import deque
from contextlib import suppress
import hashlib
import os
from pathlib import Path
import selectors
import socket
import stat
import sys
import threading
import time

from recorder_core.still_source import PRIORITY_RELAY, RelayHistory, register

ACCEPTED_SCHEMES = ("rtsp://", "rtsps://")
MAX_ELEMENT = 2 * 1024 * 1024
MAX_CLIENT_BYTES = 2 * MAX_ELEMENT
BACKLOG = 512 * 1024
BACKLOG_SECONDS = 1.5
MAX_CLIENTS = 8


def identity(camera_id, role, url, transport):
    return b"KMVMSR1 " + hashlib.sha256(
        "\0".join((str(camera_id), role, transport.lower(), url)).encode()
    ).hexdigest().encode("ascii")


def _vint(data, start, *, keep_marker=False):
    if start >= len(data):
        return None
    flag, width = 128, 1
    while flag and not data[start] & flag:
        flag >>= 1
        width += 1
    if not flag or (keep_marker and width > 4):
        raise ValueError("invalid Matroska element")
    if len(data) < start + width:
        return None
    value = int.from_bytes(data[start:start + width], "big")
    if not keep_marker:
        value &= (1 << (7 * width)) - 1
        if value == (1 << (7 * width)) - 1:
            value = None
    return value, start + width


def _elements(data, start=0):
    while start < len(data):
        key = _vint(data, start, keep_marker=True)
        size = _vint(data, key[1]) if key else None
        if size is None or size[0] is None or size[1] + size[0] > len(data):
            return
        body, end = size[1], size[1] + size[0]
        yield key[0], body, end
        start = end


def _cluster_clock(cluster, scale):
    # FFmpeg's own Matroska output uses SimpleBlocks. Include the latest
    # presentation stamp in the cluster when anchoring it to NAS receipt.
    prefix = _vint(cluster, 0, keep_marker=True)
    span = _vint(cluster, prefix[1]) if prefix else None
    if span is None:
        return None
    tick, last = None, 0
    for code, start, end in _elements(cluster, span[1]):
        if code == 0xE7 and 0 < end - start <= 8:
            tick = int.from_bytes(cluster[start:end], "big")
        elif code == 0xA3:
            track = _vint(cluster, start)
            if track and track[1] + 3 <= end:
                pos = track[1]
                last = max(last, int.from_bytes(cluster[pos:pos + 2], "big", signed=True))
    return (tick * scale, (tick + last) * scale) if tick is not None else None


class _Clusters:
    """Preserve a single Tracks header and only restart at element boundaries."""

    def __init__(self):
        self.buffer = bytearray()
        self.prefix = bytearray()
        self.segment = False
        self.header = None
        self.scale = .001

    def append(self, data):
        self.buffer.extend(data)
        while key := _vint(self.buffer, 0, keep_marker=True):
            if (size := _vint(self.buffer, key[1])) is None:
                return
            length, body = size
            code = key[0]
            if code == 0x18538067 and not self.segment and self.prefix:
                # A joined stream must not inherit a byte count from another
                # session. The live muxer emits an open-ended Segment.
                if length is not None:
                    raise ValueError("not a live Matroska segment")
                self.segment = True
                end = body
            else:
                if length is None or length > MAX_ELEMENT:
                    raise ValueError("unbounded Matroska element")
                end = body + length
            if len(self.buffer) < end:
                return
            element = bytes(self.buffer[:end])
            del self.buffer[:end]
            if code == 0x1F43B675 and self.segment:
                if self.header is None:
                    self.header = bytes(self.prefix)
                    self.prefix.clear()
                yield element
            elif self.header is None:
                if not self.prefix and code != 0x1A45DFA3:
                    raise ValueError("missing EBML header")
                self.prefix.extend(element)
                if code == 0x1549A966:
                    for field, start, stop in _elements(element, body):
                        if field == 0x2AD7B1 and 0 < stop - start <= 8:
                            scale = int.from_bytes(element[start:stop], "big") / 1e9
                            if scale > 0:
                                self.scale = scale
                if len(self.prefix) > MAX_ELEMENT:
                    raise ValueError("oversized Matroska header")


class _Viewer:
    def __init__(self):
        self.queue = deque()
        self.size = 0

    def offer(self, chunk):
        self.queue.append(memoryview(chunk))
        self.size += len(chunk)
        return self.size <= MAX_CLIENT_BYTES

    def flush(self, peer):
        # Bound the amount of work any one downstream reader can introduce.
        for _ in range(8):
            if not self.queue:
                return
            try:
                sent = peer.send(self.queue[0])
            except BlockingIOError:
                return
            self.size -= sent
            if sent == len(self.queue[0]):
                self.queue.popleft()
            else:
                self.queue[0] = self.queue[0][sent:]
                return


class RecorderRelay:
    @classmethod
    def open(cls, root, camera_id, role, url, transport, *, still=False):
        if not (root and sys.platform == "linux" and role in {"main", "sub"}
                and url and url.lower().startswith(ACCEPTED_SCHEMES)
                and transport.lower() in {"tcp", "udp", "udp_multicast", "http", "https"}):
            return None
        try:
            return cls(root, int(camera_id), role, url, transport, still=still)
        except (OSError, RuntimeError, ValueError):
            # Missing mount, rollout with older API, and short Unix-path
            # limits must not disable recording.
            return None

    def __init__(self, root, camera_id, role, url, transport, *, still=False):
        import fcntl

        base = Path(root) / ".live-relay"
        base.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = base.lstat()
        if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.geteuid() or directory.st_mode & 0o077:
            raise OSError("relay directory is not private")
        self.path = base / f"{camera_id}-{role}.sock"
        if len(os.fsencode(self.path)) >= 108:
            raise OSError("relay Unix path is too long")
        self.lock = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        self.reader = self.writer = self.listener = self.bound = None
        self.prefix = identity(camera_id, role, url, transport)
        self.finished = threading.Event()
        self.source = (root, camera_id, role, url, transport)
        self.history = None
        self.still_guard = threading.Lock()
        self.unregister_still = lambda: None
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.reader, self.writer = os.pipe()
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            with suppress(FileNotFoundError):
                if not stat.S_ISSOCK(self.path.lstat().st_mode):
                    raise OSError("relay socket name is reserved")
                self.path.unlink()
            self.listener.bind(str(self.path))
            self.bound = self.path.lstat()
            self.path.chmod(0o600)
            self.listener.setblocking(False)
            self.set_still(still)
            threading.Thread(target=self._serve, name=f"live-relay-{camera_id}-{role}", daemon=True).start()
        except BaseException:
            self.done_spawning()
            self._dispose()
            raise

    def set_still(self, enabled):
        """Change evidence collection without restarting the camera or its relay."""
        with self.still_guard:
            enabled = bool(enabled and not self.finished.is_set())
            if enabled and self.history is None:
                self.history = RelayHistory()
                self.unregister_still = register(*self.source, PRIORITY_RELAY, self.history.read)
            elif not enabled and self.history is not None:
                self.unregister_still()
                self.unregister_still = lambda: None
                self.history.close()
                self.history = None

    def args(self, command):
        # Separate *output*, not a new RTSP input; preserve the old archive
        # mux and audio encoder. The null slave keeps an unsupported/failed
        # optional mux from becoming a fatal FFmpeg output. The fifo drops
        # optional packets rather than blocking the main archive.
        return [*command, "-map", "0:v:0", "-map", "0:a?", "-c", "copy", "-f", "tee",
                "[f=null]-|[f=matroska:live=1:cluster_time_limit=250:cluster_size_limit=262144:"
                f"onfail=ignore:use_fifo=1:fifo_options=drop_pkts_on_overflow=1]pipe:{self.writer}"]

    def popen_options(self):
        return {"pass_fds": (self.writer,)}

    def done_spawning(self):
        if self.writer is not None:
            with suppress(OSError):
                os.close(self.writer)
            self.writer = None

    def _serve(self):
        viewers = {}
        recent = deque()
        recent_bytes = 0
        clusters = _Clusters()
        listening = False
        try:
            with selectors.DefaultSelector() as selector:
                def drop(peer):
                    with suppress(KeyError):
                        selector.unregister(peer)
                    viewers.pop(peer, None)
                    peer.close()

                selector.register(self.reader, selectors.EVENT_READ)
                while not self.finished.is_set():
                    for watched, mask in selector.select(timeout=0.5):
                        endpoint = watched.fileobj
                        if endpoint == self.reader:
                            data = os.read(self.reader, 64 * 1024)
                            if not data:
                                return
                            for element in clusters.append(data):
                                if self.history is not None:
                                    with suppress(ValueError, OverflowError):
                                        if (clock := _cluster_clock(element, clusters.scale)) is not None:
                                            with self.still_guard:
                                                if self.history is not None:
                                                    self.history.add(clusters.header, *clock, element, time.time(),
                                                                     time.monotonic())
                                if not listening:
                                    self.listener.listen(MAX_CLIENTS)
                                    selector.register(self.listener, selectors.EVENT_READ)
                                    listening = True
                                now = time.monotonic()
                                recent.append((now, element))
                                recent_bytes += len(element)
                                while len(recent) > 1 and (recent_bytes > BACKLOG or now - recent[0][0] > BACKLOG_SECONDS):
                                    recent_bytes -= len(recent.popleft()[1])
                                for peer, viewer in tuple(viewers.items()):
                                    if not viewer.offer(element):
                                        drop(peer)
                                    else:
                                        selector.modify(peer, selectors.EVENT_READ | selectors.EVENT_WRITE)
                        elif endpoint is self.listener:
                            peer, _ = self.listener.accept()
                            if len(viewers) >= MAX_CLIENTS:
                                peer.close()
                                continue
                            peer.setblocking(False)
                            viewer = viewers[peer] = _Viewer()
                            if not all(viewer.offer(chunk) for chunk in (
                                self.prefix, clusters.header, *(element for _, element in recent)
                            )):
                                drop(peer)
                                continue
                            selector.register(peer, selectors.EVENT_READ | selectors.EVENT_WRITE)
                        else:
                            viewer = viewers.get(endpoint)
                            if viewer is None:
                                continue
                            try:
                                # Clients never send data. Read readiness
                                # detects disconnect without waiting for a new segment.
                                if mask & selectors.EVENT_READ:
                                    try:
                                        endpoint.recv(1)
                                    except BlockingIOError:
                                        pass
                                    else:
                                        drop(endpoint)
                                        continue
                                viewer.flush(endpoint)
                                if not viewer.queue:
                                    selector.modify(endpoint, selectors.EVENT_READ)
                            except OSError:
                                drop(endpoint)
        except (ValueError, OSError):
            # Closing the tap's pipe may produce EPIPE only in the optional mux.
            pass
        finally:
            for peer in viewers:
                peer.close()
            self._dispose()

    def _dispose(self):
        self.finished.set()
        self.set_still(False)
        if self.listener is not None:
            self.listener.close()
        if self.reader is not None:
            with suppress(OSError):
                os.close(self.reader)
        if self.bound is not None:
            with suppress(OSError):
                current = self.path.lstat()
                if (current.st_dev, current.st_ino) == (self.bound.st_dev, self.bound.st_ino):
                    self.path.unlink()
        os.close(self.lock)

    def abort(self):
        self.done_spawning()
        self.finished.set()
