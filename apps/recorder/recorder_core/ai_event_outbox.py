"""Bounded handoff of confirmed AI starts and snapshots to the local API."""
from __future__ import annotations

import json
import logging
import os
import queue
import struct
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

MAX_PENDING = 256
MAX_JPEG = 128 * 1024
MAX_QUEUED_EVIDENCE_BYTES = 16 * 1024 * 1024
EVIDENCE_QUEUE_SECONDS = 2.0
PROGRESS_INTERVAL = 5
SOURCE_LIMIT = 64
PTZ_PHOTO_DELAY = 1.0
PTZ_PHOTO_DEADLINE = 4.0
OUTBOX_RETRY_DELAYS = (.5, 1, 2, 4, 8, 15)
_log = logging.getLogger(__name__)


@dataclass
class PendingStartWrite:
    header: dict
    jpeg: bytes
    identifier: str
    attempts: int = 0
    due: float = 0


def thumbnail(packet):
    import av
    from recorder_core.ai_engine import decode_keyframe

    frame = decode_keyframe(packet.codec, packet.extra, packet.data)
    if frame is None:
        return b""
    ratio = min(1, 640 / frame.width, 360 / frame.height)
    width = max(2, int(frame.width * ratio) // 2 * 2)
    height = max(2, int(frame.height * ratio) // 2 * 2)
    encoder = av.CodecContext.create("mjpeg", "w")
    encoder.width, encoder.height = width, height
    encoder.pix_fmt = "yuvj420p"
    encoder.time_base = Fraction(1, 1)
    encoder.thread_count = 1
    still = frame.reformat(width=width, height=height, format="yuvj420p")
    still.pts = 0
    blob = b"".join(bytes(part) for part in (*encoder.encode(still), *encoder.encode(None)))
    return blob if 0 < len(blob) <= MAX_JPEG else b""


def isolated_thumbnail(packet, *, timeout=1.8):
    # Keep a second decode out of the recorder process and its environment.
    data = struct.pack("!II", len(packet.extra), len(packet.data)) + packet.extra + packet.data
    opts = {"user": 65534, "group": 65534, "extra_groups": ()} if os.geteuid() == 0 else {}
    result = subprocess.run(
        [sys.executable, "-m", "recorder_core.ai_event_outbox", packet.codec],
        cwd=Path(__file__).resolve().parents[1],
        env={"PATH": os.defpath + ":/usr/local/bin", "PYTHONDONTWRITEBYTECODE": "1", "OMP_NUM_THREADS": "1"},
        input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, close_fds=True, **opts,
    )
    return result.stdout if result.returncode == 0 and 0 < len(result.stdout) <= MAX_JPEG else b""


def build_evidence(frame, deadline):
    """A retry uses the very same packet and shares the original deadline."""
    if frame is None:
        return b""
    for cap in (1.4, 1.8):
        remaining = min(cap, deadline - time.monotonic())
        if remaining < .12:
            break
        try:
            if jpeg := isolated_thumbnail(frame, timeout=remaining):
                return jpeg
        except Exception:
            pass
    return b""


def _thumbnail_worker(codec):
    import resource
    from types import SimpleNamespace
    from recorder_core.ai_engine import CODECS, EXTRA_LIMIT, PACKET_LIMIT

    if codec not in CODECS:
        return
    os.nice(12)
    resource.setrlimit(resource.RLIMIT_AS, (1024**3,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    source = sys.stdin.buffer
    extra_size, packet_size = struct.unpack("!II", source.read(8))
    if extra_size > EXTRA_LIMIT or not 0 < packet_size <= PACKET_LIMIT:
        return
    extra, data = source.read(extra_size), source.read(packet_size)
    if len(extra) == extra_size and len(data) == packet_size:
        sys.stdout.buffer.write(thumbnail(SimpleNamespace(codec=codec, extra=extra, data=data)))


class AiEventOutbox:
    def __init__(self, root):
        self.root = Path(root) / "inbox" if root else None
        self.queue = queue.Queue(SOURCE_LIMIT)
        self.closed = threading.Event()
        self.thread = None
        self.guard = threading.Lock()
        self.recent = OrderedDict()
        self.progress = {}
        self.pending_starts = set()
        self.queued_evidence = {}
        self.queued_evidence_bytes = 0
        self.delayed_photos = {}
        self.retry_writes = {}

    def _queue_start(self, key, captured, rule_id, condition, kinds, frame):
        size = len(getattr(frame, "data", b"")) + len(getattr(frame, "extra", b""))
        if self.queued_evidence_bytes + size > MAX_QUEUED_EVIDENCE_BYTES:
            frame, size = None, 0
        try:
            self.queue.put_nowait((key, captured, rule_id, condition, kinds, frame))
            if frame is not None:
                self.queued_evidence[key] = size, time.monotonic() + EVIDENCE_QUEUE_SECONDS
                self.queued_evidence_bytes += size
            return True
        except queue.Full:
            return False

    def offer(self, frame, revision, starts, window_seconds=60, *, ptz=False):
        if self.root is None or self.closed.is_set() or not revision:
            return
        key = (frame.camera, revision)
        with self.guard:
            previous = self.recent.get(key)
            if previous is not None and frame.captured <= previous:
                return
            opening = previous is None or frame.captured >= previous + window_seconds
            if opening:
                if not starts or key in self.pending_starts or len(self.pending_starts) >= SOURCE_LIMIT:
                    return
                rule_id, condition, kinds = starts[0]
                start = (key, frame.captured, rule_id, condition, kinds)
                if ptz and condition == "scene":
                    detected = time.monotonic()
                    # Keep the trigger timestamp, not the blurred trigger frame.
                    self.delayed_photos[key] = (detected, frame.generation, start)
                elif not self._queue_start(*start, frame):
                    return
                self.pending_starts.add(key)
            else:
                # Retime from the latest positive frame; coalesce the previous
                # positives, including sustained presence without a new start.
                due, _ = self.progress.get(key, (time.monotonic() + PROGRESS_INTERVAL, None))
                self.progress[key] = due, frame.captured
            self.recent[key] = frame.captured
            self.recent.move_to_end(key)
            while len(self.recent) > SOURCE_LIMIT:
                dropped, _ = self.recent.popitem(last=False)
                self.progress.pop(dropped, None)
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="ai-event-evidence", daemon=True)
                self.thread.start()

    def follow_frame(self, frame, revision):
        """Use a fresh captured keyframe; the media receiver never waits for evidence."""
        if not self.delayed_photos or self.closed.is_set() or not self.guard.acquire(blocking=False):
            return
        try:
            key = (frame.camera, revision)
            pending = self.delayed_photos.get(key)
            if pending is None:
                return
            detected, generation, start = pending
            if (generation == frame.generation and PTZ_PHOTO_DELAY <= frame.arrival - detected <= PTZ_PHOTO_DEADLINE
                    and self._queue_start(*start, frame)):
                del self.delayed_photos[key]
        finally:
            self.guard.release()

    def _flush_photo_deadlines(self):
        now = time.monotonic()
        with self.guard:
            for key, (detected, _generation, start) in tuple(self.delayed_photos.items()):
                if (self.closed.is_set() or now - detected >= PTZ_PHOTO_DEADLINE) and self._queue_start(*start, None):
                    del self.delayed_photos[key]

    def _write(self, header, jpeg=b"", *, identifier=None):
        self.root.mkdir(parents=True, exist_ok=True)
        with os.scandir(self.root) as entries:
            if sum(item.name.endswith(".evt") for item in entries) >= MAX_PENDING:
                return False
        event_id = identifier or uuid.uuid4().hex
        path = self.root / (event_id + ".evt")
        temporary = self.root / (event_id + ".part")
        payload = json.dumps(header, separators=(",", ":"), allow_nan=False).encode()
        try:
            with temporary.open("xb") as writer:
                writer.write(payload + b"\n")
                writer.write(jpeg)
            os.replace(temporary, path)
            return True
        finally:
            temporary.unlink(missing_ok=True)

    def _write_progress(self, key, captured):
        self._write({"v": 2, "camera_id": key[0], "revision": key[1], "captured": captured, "progress": True})

    def _flush_progress(self):
        now = time.monotonic()
        with self.guard:
            due = [(key, value[1]) for key, value in self.progress.items()
                   if key not in self.pending_starts and (self.closed.is_set() or now >= value[0])]
            for key, _ in due:
                del self.progress[key]
        for key, captured in due:
            try:
                self._write_progress(key, captured)
            except (OSError, ValueError):
                continue

    def _write_start(self, key, pending):
        written = False
        try:
            written = self._write(pending.header, pending.jpeg, identifier=pending.identifier)
        except OSError:
            pass
        except ValueError:
            pending.attempts = len(OUTBOX_RETRY_DELAYS)
        if not written and not self.closed.is_set() and pending.attempts < len(OUTBOX_RETRY_DELAYS):
            pending.due = time.monotonic() + OUTBOX_RETRY_DELAYS[pending.attempts]
            pending.attempts += 1
            self.retry_writes[key] = pending
            return
        self.retry_writes.pop(key, None)
        if not written:
            _log.warning("AI event handoff failed for camera %s after %s retries", key[0], pending.attempts)
        with self.guard:
            self.pending_starts.discard(key)

    def _run(self):
        while True:
            self._flush_photo_deadlines()
            now = time.monotonic()
            for key, pending in tuple(self.retry_writes.items()):
                if self.closed.is_set() or now >= pending.due:
                    self._write_start(key, pending)
            self._flush_progress()
            if self.closed.is_set() and self.queue.empty():
                break
            try:
                key, captured, rule_id, condition, kinds, frame = self.queue.get(timeout=.5)
            except queue.Empty:
                continue
            with self.guard:
                size, evidence_expires = self.queued_evidence.pop(key, (0, 0))
                self.queued_evidence_bytes -= size
                older = self.progress.get(key)
                if older and older[1] < captured:
                    del self.progress[key]
                else:
                    older = None
            if older:
                try:
                    self._write_progress(key, older[1])
                except (OSError, ValueError):
                    pass
            jpeg = build_evidence(frame, evidence_expires)
            header = {"v": 2, "camera_id": key[0], "revision": key[1], "captured": captured,
                      "rule_id": rule_id, "condition": condition, "objects": kinds}
            if frame is not None:
                # PTZ scene evidence may deliberately come from a later input
                # frame. The opening time of the incident never changes.
                header["photo_at"] = frame.captured
            self._write_start(key, PendingStartWrite(header, jpeg, uuid.uuid4().hex))
        self._flush_progress()

    def stop(self):
        self.closed.set()
        if self.thread is not None:
            self.thread.join(timeout=1)


if __name__ == "__main__" and len(sys.argv) == 2:
    _thumbnail_worker(sys.argv[1])
