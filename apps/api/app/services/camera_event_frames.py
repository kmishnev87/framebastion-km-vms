"""Bounded camera-event evidence from timed video, never a prerequisite for delivery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import hashlib
import logging
import math
import os
import re
import subprocess
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import delete, select

from app.db.session import SessionLocal
from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.services.ai_rule_frame import jpeg_size, run_ffmpeg
from app.services.archive_timing import indexed_segment_overlap, segment_end_sql
from app.services.camera_event_clock import utc
from app.services.camera_event_frame_work import ARCHIVE, FAST_CAPTURE_SECONDS, FIRST_PUSH_SECONDS, FRAME_WORK_CATEGORY, archive_frame_id
from app.services.camera_event_settings import camera_event_reception_selected
from app.services.recorder_event_still import event_window

WORK_WINDOW_SECONDS = FAST_CAPTURE_SECONDS
READ_TIMEOUT_SECONDS = 1.6
MATCH_SECONDS = .600  # Same inclusive forward window as Recorder's still_source.
LIVE_SCENE_SECONDS = 2.5
HLS_MAX_GAP_SECONDS = .75
WORKERS = 2
MAX_PENDING = 16
MAX_JPEG = 128 * 1024
_active: set[int] = set()
_archive_active: str | None = None
_lock = threading.Lock()
_segment_name = re.compile(r"[A-Za-z0-9_-]+\.ts\Z")
_log = logging.getLogger(__name__)
_scale = "scale=w='min(640,iw)':h='min(480,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1"


@dataclass(frozen=True)
class PendingFrame:
    camera_id: int
    event_id: str
    revision: str
    occurred: datetime
    received: datetime
    expires: datetime
    indexed: bool = True
    archive_job: str | None = None
    ai: bool = False


_pending: list[PendingFrame] = []
_archive_pending: list[PendingFrame] = []


def utc_now():
    return datetime.now(timezone.utc)


def hls_segment(playlist: Path, occurred: datetime, *, forward_gap=HLS_MAX_GAP_SECONDS) -> tuple[Path, float] | None:
    """Seek inside the segment covering the event, or accept only a tiny forward gap."""
    try:
        with playlist.open(encoding="utf-8") as handle:
            contents = handle.read(16385)
    except (OSError, ValueError):
        return None
    if len(contents) > 16384:
        return None
    stamped, duration = None, None
    possible = []
    for line in contents.splitlines():
        if line.startswith("#EXT-X-PROGRAM-DATE-TIME:"):
            try:
                stamped = datetime.fromisoformat(line.split(":", 1)[1])
            except ValueError:
                stamped = None
        elif line.startswith("#EXTINF:"):
            try:
                value = float(line.split(":", 1)[1].split(",", 1)[0])
                duration = value if math.isfinite(value) and 0 < value <= 60 else None
            except ValueError:
                duration = None
        elif line == "#EXT-X-DISCONTINUITY":
            stamped, duration = None, None
        elif line and not line.startswith("#"):
            if stamped is not None and stamped.tzinfo is not None and duration is not None and _segment_name.fullmatch(line):
                offset = (occurred - stamped).total_seconds()
                name = playlist.parent / line
                if -forward_gap <= offset < duration and not name.is_symlink() and name.is_file():
                    # Prefer footage actually containing the event. If two
                    # segments overlap, use the latest start, not an old part.
                    possible.append((max(0, -offset), -stamped.timestamp(), name, max(0, offset)))
            stamped, duration = None, None
    if possible:
        _, _, path, offset = min(possible)
        return path, offset
    return None


def _jpeg(args, expires, *, frame_filter="", read_paths=(), supplied=None):
    limit = min(READ_TIMEOUT_SECONDS, (expires - utc_now()).total_seconds())
    if limit < .25:
        return b""
    try:
        image = run_ffmpeg([*args, "-map", "0:v:0", "-an", "-sn", "-vf", frame_filter + _scale,
            "-frames:v", "1", "-threads", "1", "-q:v", "5", "-f", "mjpeg", "pipe:1"],
            timeout=limit, **({"read_paths": read_paths} if read_paths else {}),
            **({"supplied": supplied} if supplied is not None else {}))
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        _log.debug("Camera event frame read failed (%s)", type(exc).__name__)
        return b""
    return image if utc_now() <= expires and len(image) <= MAX_JPEG and jpeg_size(image, 640, 480) else b""


def _from_timed_file(path, offset, expires, *, short_segment=False):
    source = ["-threads", "1", "-noautorotate", "-i", str(path)]
    seek = ["-ss", f"{offset:.6f}"]
    # A standalone TS chunk has no reliable seek index: decode its short
    # prefix then discard frames before the target. Use indexed input seek
    # for archive files so we don't decode minutes of preceding footage.
    # A seek across missing packets can return a frame seconds later.
    # Reject that scene just like a gap in the in-memory Recorder window.
    lower = offset if short_segment else 0.
    limit = lower + MATCH_SECONDS
    # Bound input decoding even when there is no frame in the selection.
    # Allow lookahead for reordered packets without accepting a later scene.
    source = ["-t", f"{limit + 1.:.6f}", *source]
    return _jpeg(source + seek if short_segment else seek + source, expires, read_paths=(path,),
                 frame_filter=f"select='between(t,{lower:.6f},{limit:.6f})',")


def _from_recorder(window, expires):
    # Keep the original media stamps, and never let a missing decoder
    # reference turn a late frame into evidence for the earlier moment.
    return _jpeg(["-copyts", "-threads", "1", "-noautorotate", "-f", window.format, "-i", "pipe:0"], expires,
                 frame_filter=f"select='between(t,{window.lower:.6f},{window.upper:.6f})',", supplied=window.data)


def capture(camera, occurred, expires, *, indexed=True, cold=False, received=None, trace=None):
    from app.core.config import settings

    now = utc_now()
    if not occurred <= now < expires:
        return b""
    policy = camera.recording_policy or {}
    economic = policy.get("mode") == "events" and policy.get("profile") == "economical"
    received = received or now
    fresh = timedelta() <= received - occurred <= timedelta(seconds=1.5)
    existing = False
    trace = {} if trace is None else trace

    # The first-push clock includes queueing and decoding, not just polling.
    expires = min(expires, received + timedelta(seconds=FIRST_PUSH_SECONDS))
    if expires <= now:
        return b""
    stop = time.monotonic() + (expires - now).total_seconds()
    previous = None

    def remaining():
        return min(stop - time.monotonic(), (expires - utc_now()).total_seconds())

    def recorder(after=False):
        nonlocal existing, previous
        budget = remaining()
        if budget < .25:
            return b""
        trace["reads"] = trace.get("reads", 0) + 1
        window, active = event_window(settings.storage_previews, camera, occurred, after=after,
                                      timeout=min(.45, budget), trace=trace)
        existing = existing or active
        if window is None:
            return b""
        # Matroska may get a new segment UID every time it is muxed. For
        # packet buffers compare the original sequence; relay bytes are stable.
        revision = trace.get("tail")
        if revision is None:
            revision = hashlib.blake2s(window.data, digest_size=16).digest()
        key = (revision, window.format, window.lower, window.upper)
        if key == previous or remaining() < .25:
            return b""
        previous = key
        trace["decodes"] = trace.get("decodes", 0) + 1
        image = _from_recorder(window, expires)
        trace["path"] = "recorder" if image else "recorder_decode"
        return image

    if indexed:
        if image := recorder():
            return image
        from app.services.live_engine import manager
        for role in ("main", "sub", "sub2"):
            if not manager.owns_hls(camera, role):
                continue
            playlist = Path(settings.storage_previews) / "live" / str(camera.id) / role / "index.m3u8"
            part = hls_segment(playlist, occurred, forward_gap=0.)
            if part and (image := _from_timed_file(*part, expires, short_segment=True)):
                trace["path"] = "online"
                return image
    if indexed and (existing or economic and fresh):
        # Wait for the next presentation stamp of this same scene. A retry
        # never starts RTSP. Only the cold economical writer may start later.
        while remaining() > .25:
            time.sleep(min(.12, max(0., remaining() - .25)))
            if image := recorder(after=economic and fresh):
                return image
    if existing or economic or not cold or not fresh:
        trace.setdefault("path", "recorder_no_matching_frame" if existing else "no_matching_video")
        return b""
    # Only outside a scheduled recording window with always-on alerts may
    # there be no Recorder feed by design. Do not duplicate existing Live.
    from app.services.live_engine import manager
    if manager.has_camera_input(camera.id):
        trace["path"] = "online_no_matching_frame"
        return b""
    live_until = min(expires, occurred + timedelta(seconds=LIVE_SCENE_SECONDS))
    if live_until <= utc_now():
        return b""
    url = (getattr(camera, "rtsp_sub_url", None) if camera.default_record_stream == "sub"
           else getattr(camera, "rtsp_main_url", None))
    url = url or getattr(camera, "rtsp_main_url", None) or getattr(camera, "rtsp_sub_url", None)
    if not url or urlsplit(url).scheme not in {"rtsp", "rtsps"}:
        return b""
    transport = "udp" if camera.rtsp_transport == "udp" else "tcp"
    trace["path"] = "scheduled_one_shot"
    return _jpeg(["-rtsp_transport", transport, "-analyzeduration", "640000", "-probesize", "262144",
                  "-threads", "1", "-noautorotate", "-i", url], live_until, frame_filter="select='gte(t,0.4)',")


def _archive_media(db, request):
    from app.services.recording_storage import resolve_segment_file_path

    target = request.occurred.replace(tzinfo=None)
    coverage = indexed_segment_overlap(db, target, target, point=True)
    if coverage is None:
        coverage = segment_end_sql(db) > target
    candidates = (db.query(RecordingSegment)
        .filter(RecordingSegment.camera_id == request.camera_id, RecordingSegment.source == "recorder",
                RecordingSegment.ownership == "KM VMS", RecordingSegment.status.in_(("ready", "finalized")),
                RecordingSegment.deleted_at.is_(None), RecordingSegment.finalized_at.is_not(None),
                RecordingSegment.started_at <= target, coverage)
        .order_by(RecordingSegment.started_at.desc(), RecordingSegment.id.desc()).limit(4).all())
    for segment in candidates:
        try:
            path = resolve_segment_file_path(db, segment, require_exists=True)
            return path, (target - segment.started_at).total_seconds()
        except (OSError, ValueError):
            continue
    return None


def _finish_archive(db, request):
    if request.archive_job is not None or request.indexed:
        db.execute(delete(AuditEvent).where(AuditEvent.id == (request.archive_job or archive_frame_id(request.event_id)),
                   AuditEvent.category == FRAME_WORK_CATEGORY, AuditEvent.event_type == ARCHIVE))


def _record_result(request, reason, *, success=False, trace=None):
    # One result per fast job, not one message per probe. Do not mask events
    # on other cameras that happen to use the same path in the same 30s.
    trace = trace or {}
    now = utc_now()
    method = _log.info if success else _log.warning
    method("event_photo result=%s path=%s camera=%s event=%s source=%s target=%s received=%s elapsed_ms=%d "
           "ready_at=%s reads=%d decodes=%d first_ms=%s last_ms=%s",
           "ready" if success else "pending_or_unavailable", reason, request.camera_id, request.event_id,
           "ai" if request.ai else "onvif", request.occurred.isoformat(), request.received.isoformat(),
           round((now - request.received).total_seconds() * 1000), now.isoformat() if success else "-",
           trace.get("reads", 0), trace.get("decodes", 0), trace.get("first_ms", "-"), trace.get("last_ms", "-"))


def _stop_fast_wait(request):
    from app.services import camera_events as events

    with SessionLocal() as db:
        row = events.event_query(db).filter_by(id=request.event_id, target_type="camera",
                                               target_id=str(request.camera_id)).with_for_update().first()
        if row is None or not ((row.event_metadata or {}).get("photo_fast") or (row.event_metadata or {}).get("photo_pending")):
            return
        durable = db.get(AuditEvent, archive_frame_id(request.event_id)) is not None
        if durable and not (row.event_metadata or {}).get("photo_fast"):
            return
        row.event_metadata = {**row.event_metadata, "photo_fast": False, "photo_pending": durable}
        from app.services.mobile_push import signal_change, wake_local
        signal_change(db)
        db.commit()
        wake_local()


def _work(request):
    from app.services import camera_events as events
    from app.services.ai_event_history import frame_path
    from app.services.ai_recording import ai_policy_supported
    from app.services.camera_events_worker import camera_receiving_revision
    from app.services.recording_schedule import recording_window_open

    global _archive_active
    camera_id, revision = request.camera_id, request.revision

    def eligible(camera):
        if camera is None or camera.deleted_at is not None or camera.status == "deleting":
            return False
        if request.ai:
            return ai_policy_supported(camera) and revision == str(camera.recording_policy["revision"])
        return camera_event_reception_selected(camera) and (revision is None or revision == camera_receiving_revision(camera))

    def same_event(event):
        return event is not None and (((event.event_metadata or {}).get("origin") == events.AI_ORIGIN) == request.ai)

    flag = "ai_snapshot" if request.ai else "camera_snapshot"
    trace = {}
    try:
        with SessionLocal() as db:
            camera = db.get(Camera, camera_id)
            if not eligible(camera):
                if request.archive_job is not None:
                    _finish_archive(db, request)
                    db.commit()
                return
            media = None
            cold = False
            if request.archive_job is not None:
                event = events.event_query(db).filter_by(id=request.event_id, target_type="camera", target_id=str(camera_id)).first()
                if not same_event(event) or ((event.event_metadata or {}).get(flag) is True
                        and frame_path(request.event_id).is_file()):
                    _finish_archive(db, request)
                    db.commit()
                    return
                media = _archive_media(db, request)
            else:
                policy = camera.recording_policy or {}
                cold = bool(not request.ai and camera.enabled and policy.get("mode") == "scheduled"
                            and (policy.get("schedule") or {}).get("alerts") == "always"
                            and not recording_window_open(db, policy, request.occurred)
                            and not recording_window_open(db, policy, utc_now()))
            db.expunge(camera)  # No DB transaction held during network I/O.
        if request.archive_job is not None:
            trace["path"] = "archive" if media else "archive_not_available"
            image = _from_timed_file(*media, request.expires) if media else b""
            if request.ai and not image:
                from app.core.config import settings
                window, _ = event_window(settings.storage_previews, camera, request.occurred)
                if window is not None:
                    image = _from_recorder(window, request.expires)
                    if image:
                        trace["path"] = "recorder"
        else:
            image = capture(camera, request.occurred, request.expires, indexed=request.indexed, cold=cold,
                            received=request.received, trace=trace)
        if not image:
            if request.archive_job is None:
                _record_result(request, trace.get("path", "fast_budget"), trace=trace)
            return
        with SessionLocal() as db:
            current = db.execute(select(Camera).where(Camera.id == camera_id).with_for_update()).scalar_one_or_none()
            if not eligible(current) or camera_receiving_revision(camera) != camera_receiving_revision(current):
                return
            event = events.event_query(db).filter_by(id=request.event_id, target_type="camera", target_id=str(camera_id)).with_for_update().first()
            if not same_event(event):
                return
            target = frame_path(request.event_id)
            if (event.event_metadata or {}).get(flag) is True and target.is_file():
                if request.archive_job is not None or request.indexed:
                    _finish_archive(db, request)
                    db.commit()
                return
            part = target.with_suffix(".part")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with part.open("xb") as output:
                    output.write(image)
                os.replace(part, target)
                event.event_metadata = {**(event.event_metadata or {}), flag: True,
                                       "photo_fast": False, "photo_pending": False, "photo_source": trace.get("path", "recorder")}
                events.touch_event_photo(db)
                _finish_archive(db, request)
                db.commit()
            finally:
                part.unlink(missing_ok=True)
        events.notify_change()  # Refresh the existing row, not a new alert or unread item.
        from app.services.mobile_push import wake_local
        wake_local()
        _record_result(request, trace.get("path", "recorder"), success=True, trace=trace)
    except Exception as exc:
        # Evidence is optional; no credential, URL or camera error enters logs
        # or the notification payload from this path.
        _log.debug("Camera event evidence not saved (%s)", type(exc).__name__)
        _record_result(request, "archive_capture_error" if request.archive_job else "fast_capture_error", trace=trace)
    finally:
        if request.archive_job is None:
            try:
                _stop_fast_wait(request)
            except Exception:
                pass  # The persisted two-second push deadline is independent.
        with _lock:
            if request.archive_job is not None:
                _archive_active = None
            else:
                _active.discard(camera_id)
            _start_pending()


def _start_pending():
    global _archive_active
    was_full = len(_archive_pending) >= MAX_PENDING
    now = utc_now()
    for request in _pending:
        if request.expires <= now:
            _record_result(request, "fast_queue_deadline")
    _pending[:] = [request for request in _pending if request.expires > now]
    _archive_pending[:] = [request for request in _archive_pending if request.expires > now]
    for source in (_pending, _archive_pending):
        for request in tuple(source):
            archival = request.archive_job is not None
            if archival:
                if _archive_active is not None:
                    break
            else:
                if len(_active) >= WORKERS:
                    break
                if request.camera_id in _active:
                    continue
            source.remove(request)
            if archival:
                _archive_active = request.archive_job
            else:
                _active.add(request.camera_id)
            try:
                threading.Thread(target=_work, args=(request,), name="camera-event-frame", daemon=True).start()
            except RuntimeError:
                if archival:
                    _archive_active = None
                else:
                    _active.discard(request.camera_id)
                _record_result(request, "capture_worker_unavailable")
    if was_full and len(_archive_pending) < MAX_PENDING:
        from app.services.ai_event_history import wake_frame_jobs

        wake_frame_jobs()


def archive_queue_capacity():
    with _lock:
        return MAX_PENDING - len(_archive_pending)


def queue_frame(camera_id, event_id, revision, occurred, received=None, *, indexed=True, ai=False):
    received = utc(received) if received else utc_now()
    # A notification cannot actually originate in the future. Receipt is the
    # earliest evidence boundary we know when the camera clock is ahead.
    occurred = min(utc(occurred), received)
    request = PendingFrame(camera_id, event_id, revision, occurred, received,
                           received + timedelta(seconds=WORK_WINDOW_SECONDS), indexed, ai=ai)
    with _lock:
        _start_pending()
        if len(_pending) < MAX_PENDING and request.expires > utc_now():
            _pending.append(request)
            _start_pending()
            return
    try:
        _record_result(request, "fast_queue_deadline" if request.expires <= utc_now() else "fast_queue_full")
        _stop_fast_wait(request)
    except Exception:
        pass


def report_archive_expired(request):
    _record_result(request, "archive_evidence_expired")


def archive_request(job):
    data = job.event_metadata or {}
    try:
        camera, revision = data["camera_id"], data["revision"]
        occurred, expires = (datetime.fromisoformat(data[key]) for key in ("occurred", "expires"))
        received = datetime.fromisoformat(data["received"]) if "received" in data else occurred
        if (type(camera) is not int or camera <= 0 or not isinstance(revision, str) or not 1 <= len(revision) <= 64
                or occurred.tzinfo is None or expires.tzinfo is None or received.tzinfo is None
                or occurred > received + timedelta(seconds=5)
                or not timedelta() < expires - received <= timedelta(minutes=62)):
            return None
        return PendingFrame(camera, str(UUID(job.target_id)), revision, utc(occurred), utc(received),
                            utc(expires), archive_job=str(UUID(job.id)), ai=data.get("ai") is True)
    except (TypeError, ValueError, KeyError, OverflowError):
        return None


def queue_archive_frames(requests):
    with _lock:
        _start_pending()
        queued = {_archive_active, *(request.archive_job for request in _archive_pending)}
        for request in requests:
            if len(_archive_pending) >= MAX_PENDING:
                break
            if request.archive_job not in queued:
                _archive_pending.append(request)
                queued.add(request.archive_job)
        _start_pending()
