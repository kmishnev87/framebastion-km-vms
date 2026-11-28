"""Bounded camera-event evidence from timed video, never a prerequisite for delivery."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import logging
import math
import os
import re
import subprocess
import threading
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
from app.services.camera_event_frame_work import ARCHIVE, FAST_CAPTURE_SECONDS, FRAME_WORK_CATEGORY, archive_frame_id
from app.services.camera_event_settings import camera_event_reception_selected

WORK_WINDOW_SECONDS = FAST_CAPTURE_SECONDS
READ_TIMEOUT_SECONDS = 1.6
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


_pending: list[PendingFrame] = []
_archive_pending: list[PendingFrame] = []


def utc_now():
    return datetime.now(timezone.utc)


def hls_segment(playlist: Path, occurred: datetime) -> tuple[Path, float] | None:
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
                if -HLS_MAX_GAP_SECONDS <= offset < duration and not name.is_symlink() and name.is_file():
                    # Prefer footage actually containing the event. If two
                    # segments overlap, use the latest start, not an old part.
                    possible.append((max(0, -offset), -stamped.timestamp(), name, max(0, offset)))
            stamped, duration = None, None
    if possible:
        _, _, path, offset = min(possible)
        return path, offset
    return None


def _jpeg(args, expires, *, frame_filter="", read_paths=()):
    limit = min(READ_TIMEOUT_SECONDS, (expires - utc_now()).total_seconds())
    if limit < .25:
        return b""
    try:
        image = run_ffmpeg([*args, "-map", "0:v:0", "-an", "-sn", "-vf", frame_filter + _scale,
            "-frames:v", "1", "-threads", "1", "-q:v", "5", "-f", "mjpeg", "pipe:1"],
            timeout=limit, **({"read_paths": read_paths} if read_paths else {}))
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
    return _jpeg(source + seek if short_segment else seek + source, expires, read_paths=(path,))


def capture(camera, occurred, expires, *, indexed=True):
    from app.core.config import settings

    track = "sub" if camera.default_live_stream == "sub" and camera.rtsp_sub_url else "main"
    now = utc_now()
    if not occurred <= now < expires:
        return b""
    if indexed:
        playlist = Path(settings.storage_previews) / "live" / str(camera.id) / track / "index.m3u8"
        part = hls_segment(playlist, occurred)
        if part and (image := _from_timed_file(*part, expires, short_segment=True)):
            return image
    policy = camera.recording_policy or {}
    if policy.get("mode") == "events" and policy.get("profile") == "economical":
        return b""
    # Worker time is budgeted from NAS receipt; live footage has a separate,
    # much shorter relevance window. A real late alarm needs retained video.
    live_until = min(expires, occurred + timedelta(seconds=LIVE_SCENE_SECONDS))
    if live_until <= utc_now():
        return b""
    url = camera.rtsp_sub_url if track == "sub" else camera.rtsp_main_url
    if not url or urlsplit(url).scheme not in {"rtsp", "rtsps"}:
        return b""
    transport = "udp" if camera.rtsp_transport == "udp" else "tcp"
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


def _work(request):
    from app.services import camera_events as events
    from app.services.ai_event_history import frame_path
    from app.services.camera_events_worker import camera_receiving_revision

    global _archive_active
    camera_id, revision = request.camera_id, request.revision

    def eligible(camera):
        return (camera is not None and camera.deleted_at is None and camera.status != "deleting"
                and camera_event_reception_selected(camera)
                and (revision is None or revision == camera_receiving_revision(camera)))

    try:
        with SessionLocal() as db:
            camera = db.get(Camera, camera_id)
            if not eligible(camera):
                if request.archive_job is not None:
                    _finish_archive(db, request)
                    db.commit()
                return
            media = None
            if request.archive_job is not None:
                event = events.event_query(db).filter_by(id=request.event_id, target_type="camera", target_id=str(camera_id)).first()
                if event is None or (event.event_metadata or {}).get("origin") == events.AI_ORIGIN or (
                        (event.event_metadata or {}).get("camera_snapshot") is True
                        and frame_path(request.event_id).is_file()):
                    _finish_archive(db, request)
                    db.commit()
                    return
                media = _archive_media(db, request)
            db.expunge(camera)  # No DB transaction held during network I/O.
        if request.archive_job is not None:
            image = _from_timed_file(*media, request.expires) if media else b""
        else:
            image = capture(camera, request.occurred, request.expires, indexed=request.indexed)
        if not image:
            return
        with SessionLocal() as db:
            current = db.execute(select(Camera).where(Camera.id == camera_id).with_for_update()).scalar_one_or_none()
            if not eligible(current) or camera_receiving_revision(camera) != camera_receiving_revision(current):
                return
            event = events.event_query(db).filter_by(id=request.event_id, target_type="camera", target_id=str(camera_id)).with_for_update().first()
            if event is None or (event.event_metadata or {}).get("origin") == events.AI_ORIGIN:
                return
            target = frame_path(request.event_id)
            if (event.event_metadata or {}).get("camera_snapshot") is True and target.is_file():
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
                event.event_metadata = {**(event.event_metadata or {}), "camera_snapshot": True}
                from app.services.mobile_push import signal_change
                signal_change(db)
                _finish_archive(db, request)
                db.commit()
            finally:
                part.unlink(missing_ok=True)
        events.notify_change()  # Refresh the existing row, not a new alert or unread item.
        from app.services.mobile_push import wake_local
        wake_local()
    except Exception as exc:
        # Evidence is optional; no credential, URL or camera error enters logs
        # or the notification payload from this path.
        _log.debug("Camera event evidence not saved (%s)", type(exc).__name__)
    finally:
        with _lock:
            _active.discard(camera_id)
            if request.archive_job is not None:
                _archive_active = None
            _start_pending()


def _start_pending():
    global _archive_active
    was_full = len(_archive_pending) >= MAX_PENDING
    now = utc_now()
    _pending[:] = [request for request in _pending if request.expires > now]
    _archive_pending[:] = [request for request in _archive_pending if request.expires > now]
    for source in (_pending, _archive_pending):
        for request in tuple(source):
            if len(_active) >= WORKERS or request.archive_job is not None and _archive_active is not None:
                break
            if request.camera_id in _active:
                continue
            source.remove(request)
            _active.add(request.camera_id)
            if request.archive_job is not None:
                _archive_active = request.archive_job
            try:
                threading.Thread(target=_work, args=(request,), name="camera-event-frame", daemon=True).start()
            except RuntimeError:
                _active.discard(request.camera_id)
                if request.archive_job is not None:
                    _archive_active = None
    if was_full and len(_archive_pending) < MAX_PENDING:
        from app.services.ai_event_history import wake_frame_jobs

        wake_frame_jobs()


def archive_queue_capacity():
    with _lock:
        return MAX_PENDING - len(_archive_pending)


def queue_frame(camera_id, event_id, revision, occurred, received=None, *, indexed=True):
    received = utc(received) if received else utc_now()
    # A notification cannot actually originate in the future. Receipt is the
    # earliest evidence boundary we know when the camera clock is ahead.
    occurred = min(utc(occurred), received)
    request = PendingFrame(camera_id, event_id, revision, occurred, received,
                           received + timedelta(seconds=WORK_WINDOW_SECONDS), indexed)
    with _lock:
        _start_pending()
        if len(_pending) < MAX_PENDING and request.expires > utc_now():
            _pending.append(request)
            _start_pending()


def archive_request(job):
    data = job.event_metadata or {}
    try:
        camera, revision = data["camera_id"], data["revision"]
        occurred, expires = (datetime.fromisoformat(data[key]) for key in ("occurred", "expires"))
        if (type(camera) is not int or camera <= 0 or not isinstance(revision, str) or not 1 <= len(revision) <= 64
                or occurred.tzinfo is None or expires.tzinfo is None
                or not timedelta() < expires - occurred <= timedelta(minutes=62)):
            return None
        return PendingFrame(camera, str(UUID(job.target_id)), revision, utc(occurred), utc(occurred),
                            utc(expires), archive_job=str(UUID(job.id)))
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
