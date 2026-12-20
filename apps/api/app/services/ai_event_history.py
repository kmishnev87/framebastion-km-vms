"""Private local inbox → the existing camera-event history, never a public ingest API."""
from __future__ import annotations

from bisect import bisect_left
from itertools import islice
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID
from sqlalchemy import and_, case, func, or_

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.services import camera_alert_episodes as episodes, camera_events as events
from app.services.ai_recording import ai_policy_supported
from app.services.ai_rule_frame import jpeg_size
from app.services.archive_timing import segment_end_sql, segment_interval
from app.services.camera_event_frame_work import (
    ARCHIVE, ARCHIVE_RETRY_SECONDS, DELETE, FRAME_WORK_CATEGORY, LEGACY_LINK, expects_archive,
    stage_archive_frame,
)
from app.services.recording_schedule import alerts_allowed
from app.services.timezone_contract import storage_naive_utc_to_aware_utc

ORIGIN = "nas_ai"
MAX_JPEG = 128 * 1024
OBJECTS = ("person", "vehicle", "animal")
RULE_KINDS = {"enter": "intrusion", "exit": "intrusion", "crossing": "line_crossing", "dwell": "loitering", "scene": "motion"}
_HEX = re.compile(r"[a-f0-9]{32}\Z")
_stop = threading.Event()
_wake = threading.Event()
_jobs_changed = threading.Event()
_inbox_changed = threading.Event()
_thread = None
_log = logging.getLogger(__name__)
_ARCHIVE_BATCH = 4
_HOUSEKEEPING_BATCH = 60
_INBOX_BATCH = 24
_SAFETY_PROBE_SECONDS = 60
_NO_WATCH_PROBE_SECONDS = 1.5
_FAILED_RETRY_SECONDS = 2
_BACKLOG_DELAY_SECONDS = .25
_DELETE_RETRY_SECONDS = 60
_ORPHAN_GRACE_SECONDS = 900
_RECONCILE_LIMIT = 128
_RECONCILE_SLICE_SECONDS = 45
_RECONCILE_RESTART_SECONDS = 86400


def root():
    return Path(settings.storage_previews) / ".ai-events"


def frame_path(event_id):
    return root() / "frames" / (UUID(str(event_id)).hex + ".jpg")


def _link_recordings(db, pending):
    """Resolve one bounded batch, also recognizing a finalized file since deleted."""
    if not pending:
        return {}
    ranges = {}
    for camera_id, instant, event_id in pending:
        instant = storage_naive_utc_to_aware_utc(instant).replace(tzinfo=None)
        ranges.setdefault(camera_id, []).append((instant, event_id))
    windows = []
    end_column = segment_end_sql(db)
    for camera_id, values in ranges.items():
        values.sort()
        windows.append(and_(RecordingSegment.camera_id == camera_id, RecordingSegment.started_at <= values[-1][0],
                            end_column > values[0][0]))
    rows = (db.query(RecordingSegment)
            .filter(RecordingSegment.source == "recorder", RecordingSegment.ownership == "KM VMS",
                    RecordingSegment.status.in_(("ready", "finalized", "deleted")),
                    RecordingSegment.finalized_at.isnot(None), or_(*windows))
            .order_by(RecordingSegment.started_at.desc(), RecordingSegment.id.desc()).yield_per(128))
    result = {}
    for seg in rows:
        interval = segment_interval(seg)
        if interval is None:
            continue
        values = ranges[seg.camera_id]
        start, end = bisect_left(values, (interval[0], "")), bisect_left(values, (interval[1], ""))
        for _, event_id in values[start:end]:
            # A covering file that is still retained wins over a tombstone.
            lost = seg.deleted_at is not None or seg.status == "deleted"
            if event_id not in result or (result[event_id][1] and not lost):
                result[event_id] = (seg.id, lost)
        if len(result) == len(pending) and all(not lost for _, lost in result.values()):
            break
    return result


def _header(handle):
    line = handle.readline(4097)
    if len(line) > 4096 or not line.endswith(b"\n"):
        raise ValueError("invalid_ai_event_header")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("invalid_ai_event_envelope")
    return value


def _read(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("invalid_ai_event_file")
    with path.open("rb") as handle:
        header = _header(handle)
        jpeg = handle.read(MAX_JPEG + 1)
    if len(jpeg) > MAX_JPEG:
        raise ValueError("invalid_ai_event_envelope")
    if jpeg and (not jpeg.endswith(b"\xff\xd9") or not jpeg_size(jpeg, 640, 360)):
        jpeg = b""  # An invalid still cannot remove an otherwise valid event.
    return header, jpeg


def _queued_events(paths):
    # A final progress pulse and the next opening can be written in the same
    # filesystem clock tick. Order by captured video time, not file mtime or UUID.
    ordered = []
    for changed, path in paths:
        try:
            with path.open("rb") as handle:
                captured = episodes.timestamp(_header(handle).get("captured"))
            if captured is None:
                raise ValueError("invalid_ai_event_timestamp")
            ordered.append((captured, changed, path))
        except (ValueError, FileNotFoundError):
            path.unlink(missing_ok=True)
    return [path for _, _, path in sorted(ordered)]


def _sensor_identity(camera, value):
    policy = camera.recording_policy
    rule_id, condition, objects = value.get("rule_id"), value.get("condition"), value.get("objects")
    if (not isinstance(objects, list) or len(objects) > 3 or any(kind not in OBJECTS for kind in objects)
            or not isinstance(condition, str)):
        return None
    kinds = [kind for kind in OBJECTS if kind in objects]
    config = policy.get("ai_rules")
    if config:
        if not isinstance(rule_id, str) or len(rule_id) > 64:
            return None
        rule = next((item for item in config.get("rules", []) if item["id"] == rule_id), None)
        if not rule or not set(kinds).issubset(rule["classes"]):
            return None
        scene_objects = rule["kind"] == "scene" and rule.get("scene_objects") is True and condition == "presence"
        if rule["kind"] != condition and not scene_objects:
            return None
        name = rule.get("name", "")
        scope = "line" if condition == "crossing" else "zone" if rule.get("points") or condition in {"enter", "exit", "dwell"} else "frame"
    else:
        selected = policy.get("event_kinds") or []
        if rule_id is not None or condition not in {"presence", "scene"} or not set(kinds).issubset(selected):
            return None
        if condition == "scene" and "motion" not in selected:
            return None
        name, scope = "", "frame"
    if (condition == "scene") != (not kinds) or condition not in ("presence", *RULE_KINDS):
        return None
    return rule_id, condition, kinds, str(name or "")[:48], scope


def ingest(db, path, *, received=None):
    """The file is removed by the caller only after a commit or a permanent rejection."""
    identifier = str(UUID(hex=path.stem))
    value, jpeg = _read(path)
    clock_at = received
    received = received or events.now_utc()
    camera_id, revision, captured = value.get("camera_id"), value.get("revision"), value.get("captured")
    if (value.get("v") not in (1, 2) or type(camera_id) is not int or not 1 <= camera_id <= 2**31 - 1
            or type(revision) is not int or revision < 1 or type(captured) not in (int, float)):
        return False
    try:
        occurred = datetime.fromtimestamp(captured, timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError, OverflowError, OSError):
        return False
    if not received - timedelta(minutes=10) <= occurred <= received + timedelta(seconds=5):
        return False
    camera = db.query(Camera).filter(Camera.id == camera_id).populate_existing().with_for_update().first()
    if (camera is None or camera.deleted_at is not None or camera.status == "deleting" or not camera.enabled
            or not ai_policy_supported(camera) or camera.recording_policy["revision"] != revision):
        return False
    if not alerts_allowed(db, camera.recording_policy, occurred):
        return False
    minutes = episodes.settings_from(camera.recording_policy)
    if value.get("v") == 2 and value.get("progress") is True:
        episodes.admit(db, camera, source="ai", at=captured, minutes=minutes)
        db.commit()
        return False   # Extends the current window, never adds a history row or wakes push.
    resolved = _sensor_identity(camera, value)
    if not resolved or db.get(AuditEvent, identifier) is not None:
        return False
    rule_id, condition, kinds, rule_name, scope = resolved
    kind = (kinds[0] if condition == "presence" else RULE_KINDS[condition])
    admitted = episodes.admit(db, camera, source="ai", at=captured, minutes=minutes, identifier=identifier)
    if admitted is None or not admitted.opening:
        db.commit()
        return False
    picture_saved = False
    if jpeg:
        destination = frame_path(identifier)
        temporary = destination.with_suffix(".part")
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            with temporary.open("wb") as output:
                output.write(jpeg)
            os.replace(temporary, destination)
            picture_saved = True
        except OSError:
            pass
        finally:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
    photo_at = value.get("photo_at")
    target = occurred
    if type(photo_at) in (float, int) and captured <= photo_at <= captured + 5:
        target = datetime.fromtimestamp(photo_at, timezone.utc).replace(tzinfo=None)
    target = min(target, received)
    fallback = not picture_saved and expects_archive(db, camera, target)
    if fallback:
        stage_archive_frame(db, camera_id=camera_id, event_id=identifier, revision=str(revision),
                            occurred=target.replace(tzinfo=timezone.utc), received=received.replace(tzinfo=timezone.utc),
                            segment_minutes=camera.segment_minutes, ai=True)
    row = AuditEvent(id=identifier, created_at=received, category=events.CATEGORY, event_type="camera." + kind,
                     severity="info", message_ru="Событие AI", message_en="AI event", target_type="camera",
                     target_id=str(camera_id), target_name=camera.name, event_metadata={
                         "origin": ORIGIN, "ai_condition": condition, "ai_rule_id": rule_id, "ai_rule_name": rule_name, "ai_scope": scope,
                         "ai_snapshot": picture_saved, "photo_pending": not picture_saved, "photo_fast": not picture_saved,
                         "ai_notify": True, "ai_record": camera.recording_policy["mode"] == "events",
                         "ai_captured_epoch": captured,
                         "occurred_at": occurred.replace(tzinfo=timezone.utc).isoformat(), "occurrences": 1,
                         "rule_kind": RULE_KINDS.get(condition), "object_kinds": kinds,
                         "object_kind": kinds[0] if kinds else None, **admitted.metadata,
                     })
    db.add(row)
    db.flush()
    from app.services.mobile_push import wake_local

    events.auto_read_new_event(db, row, received)
    events.touch_attention(db, unread_delta=int((row.event_metadata or {}).get("ai_notify") is not False),
                           history_delta=1, publishing=row, clock_at=clock_at)
    db.commit()
    if picture_saved:
        ready = datetime.now(timezone.utc).replace(tzinfo=None)
        _log.info("event_photo result=ready path=ai_frame camera=%s event=%s source=ai target=%s received=%s "
                  "elapsed_ms=%d ready_at=%s reads=0 decodes=0",
                  camera_id, identifier, target.isoformat() + "Z", received.isoformat() + "Z",
                  round((ready - received).total_seconds() * 1000), ready.isoformat() + "Z")
    if fallback:
        wake_frame_jobs()
    events.notify_change()
    wake_local()
    if not picture_saved:
        from app.services.camera_event_frames import queue_frame
        queue_frame(camera_id, identifier, str(revision), target, received, ai=True)
    return True


def _work_items(db):
    return db.query(AuditEvent).filter(AuditEvent.category == FRAME_WORK_CATEGORY)


def _next_frame_job(db, now, *, include_archive):
    run_after = case((AuditEvent.event_type == LEGACY_LINK, now), else_=AuditEvent.created_at)
    kinds = (DELETE, LEGACY_LINK, ARCHIVE) if include_archive else (DELETE, LEGACY_LINK)
    return (_work_items(db).filter(AuditEvent.event_type.in_(kinds))
            .with_entities(func.min(run_after)).scalar())


def _process_frame_jobs(db, *, now, archive_slots=_ARCHIVE_BATCH):
    """Lock only the work this pass can handle, with a quota for each lane."""
    ordered = _work_items(db).order_by(AuditEvent.created_at, AuditEvent.id)
    archives = ordered.filter(AuditEvent.event_type == ARCHIVE, AuditEvent.created_at <= now).limit(
        archive_slots).with_for_update(skip_locked=True).all() if archive_slots else []
    housekeeping = ordered.filter(or_(and_(AuditEvent.event_type == DELETE, AuditEvent.created_at <= now),
                                     AuditEvent.event_type == LEGACY_LINK)).limit(
        _HOUSEKEEPING_BATCH).with_for_update(skip_locked=True).all()
    jobs = archives + housekeeping
    if not jobs:
        return
    deletion_ids = [job.target_id for job in jobs if job.event_type == DELETE]
    # The event deletion and its intent share a transaction. Never delete
    # evidence if that event is still present (e.g. a restored history).
    preserved = {row.id for row in events.event_query(db).with_entities(AuditEvent.id)
                 .filter(AuditEvent.id.in_(deletion_ids)).all()} if deletion_ids else set()
    archive, expired = [], []
    for job in jobs:
        if job.event_type == ARCHIVE:
            from app.services.camera_event_frames import archive_request, report_archive_expired

            request = archive_request(job)
            if request is None or request.expires.replace(tzinfo=None) <= now:
                if request is not None:
                    report_archive_expired(request)
                expired.append(job.target_id)
                db.delete(job)
            else:
                # Claim for a bounded interval before handing off. Failure,
                # restart or a full worker queue just leaves a due retry.
                data = job.event_metadata or {}
                retry = data.get("retry")
                retry = max(0, min(retry, 3)) if type(retry) is int else 0
                job.created_at = min(request.expires.replace(tzinfo=None),
                                     now + timedelta(seconds=ARCHIVE_RETRY_SECONDS << retry))
                job.event_metadata = {**data, "retry": retry + 1}
                archive.append(request)
            continue
        if job.event_type == DELETE and job.target_id not in preserved:
            try:
                frame_path(job.target_id).unlink(missing_ok=True)
            except OSError:
                job.created_at = now + timedelta(seconds=_DELETE_RETRY_SECONDS)
                continue
            except ValueError:
                pass  # A malformed legacy identifier cannot name a frame.
        db.delete(job)
    db.commit()
    if expired:
        # A writer locks event -> work. Never invert that order while expiring
        # a job; the work locks were released by the preceding commit.
        expired_events = events.event_query(db).filter(AuditEvent.id.in_(expired)).with_for_update().all()
        for event in expired_events:
            data = event.event_metadata or {}
            if data.get("photo_pending"):
                event.event_metadata = {**data, "photo_pending": False, "photo_fast": False}
        db.commit()
    if archive:
        from app.services.camera_event_frames import queue_archive_frames

        queue_archive_frames(archive)


class _FrameReconciliation:
    """Legacy/orphan tail only: no sorting, full read, or locks on retained JPEGs."""
    def __init__(self):
        self.entries = None
        self.scan_after = 0.0

    def close(self):
        if self.entries is not None:
            self.entries.close()
            self.entries = None

    def step(self, db, *, now, monotonic):
        if monotonic < self.scan_after:
            return
        self.scan_after = monotonic + _RECONCILE_SLICE_SECONDS
        if self.entries is None:
            try:
                self.entries = os.scandir(root() / "frames")
            except FileNotFoundError:
                return
        entries = list(islice(self.entries, _RECONCILE_LIMIT))
        if len(entries) < _RECONCILE_LIMIT:
            self.close()
            self.scan_after = monotonic + _RECONCILE_RESTART_SECONDS
        cutoff = time.time() - _ORPHAN_GRACE_SECONDS
        files = []
        for entry in entries:
            name, _, suffix = entry.name.rpartition(".")
            if suffix not in ("jpg", "part") or not _HEX.fullmatch(name):
                continue
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                prior = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if prior.st_mtime > cutoff:
                continue  # A transaction may still be publishing this frame.
            files.append((str(UUID(hex=name)) if suffix == "jpg" else None, Path(entry.path), prior))
        identifiers = [identifier for identifier, _, _ in files if identifier is not None]
        rows = {row.id: row for row in events.event_query(db)
                .filter(AuditEvent.id.in_(identifiers)).all()} if identifiers else {}
        # A lost/failed transaction above never invalidates JPEG evidence. An
        # orphan must be old, lack an event, and still be the exact same file.
        for identifier, path, prior in files:
            if identifier in rows:
                continue
            try:
                current = path.lstat()
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) == (
                        prior.st_dev, prior.st_ino, prior.st_size, prior.st_mtime_ns):
                    path.unlink(missing_ok=True)
            except OSError:
                continue


def wake_frame_jobs():
    _jobs_changed.set()
    _wake.set()


def _wake_inbox():
    _inbox_changed.set()
    _wake.set()


def _observe_inbox(stop, ready):
    """Both containers use the same local mount; watch only atomic publishes."""
    try:
        from watchfiles import Change, watch
    except ImportError:
        return  # The worker falls back to the previous polling cadence.

    def published(change, path):
        return change in (Change.added, Change.modified) and (path.endswith(".evt") or path.endswith("/archive-ready.wake"))

    while not stop.is_set():
        try:
            inbox = root() / "inbox"
            inbox.mkdir(parents=True, exist_ok=True)
            for changes in watch(inbox, watch_filter=published, recursive=False, force_polling=False,
                                 debounce=100, step=50, rust_timeout=1000, yield_on_timeout=True, stop_event=stop):
                if not ready.is_set() or any(path.endswith(".evt") for _change, path in changes):
                    ready.set()
                    _wake_inbox()  # Close the scan/observer startup gap, too.
                if any(path.endswith("/archive-ready.wake") for _change, path in changes):
                    wake_frame_jobs()
        except Exception:
            pass  # A temporary mount/watcher failure must not stop intake.
        finally:
            ready.clear()
            _wake.set()
        stop.wait(30)


def _drain_inbox():
    paths = []
    expires = time.time() - 300
    try:
        with os.scandir(root() / "inbox") as entries:
            for entry in entries:
                name, _, suffix = entry.name.rpartition(".")
                if not _HEX.fullmatch(name) or suffix not in {"evt", "part"} or not entry.is_file(follow_symlinks=False):
                    continue
                try:
                    changed = entry.stat(follow_symlinks=False).st_mtime
                except FileNotFoundError:
                    continue
                file = Path(entry.path)
                if suffix == "evt":
                    paths.append((changed, file))
                elif changed < expires:
                    file.unlink(missing_ok=True)
    except FileNotFoundError:
        return False
    ordered = _queued_events(paths)
    for path in ordered[:_INBOX_BATCH]:
        if _stop.is_set():
            break
        with SessionLocal() as db:
            try:
                ingest(db, path)
            except (ValueError, FileNotFoundError):
                pass
        path.unlink(missing_ok=True)
    return len(ordered) > _INBOX_BATCH


def _frame_job_delay():
    from app.services.camera_event_frames import archive_queue_capacity

    slots = min(_ARCHIVE_BATCH, archive_queue_capacity())
    with SessionLocal() as db:
        now = events.now_utc()
        due = _next_frame_job(db, now, include_archive=slots > 0)
        if due is not None and due <= now:
            _process_frame_jobs(db, now=now, archive_slots=slots)
            due = _next_frame_job(db, now, include_archive=archive_queue_capacity() > 0)
    if due is None:
        return _SAFETY_PROBE_SECONDS
    return min(_SAFETY_PROBE_SECONDS, max(_BACKLOG_DELAY_SECONDS, (due - events.now_utc()).total_seconds()))


def _work():
    reconciler = _FrameReconciliation()
    observing, observer_stop = threading.Event(), threading.Event()
    observer = threading.Thread(target=_observe_inbox, args=(observer_stop, observing), name="ai-event-inbox", daemon=True)
    try:
        observer.start()
    except RuntimeError:
        observer = None  # An unavailable watcher is not an unavailable intake.
    jobs_after = block_jobs = block_inbox = 0.0
    last_inbox = float("-inf")
    inbox_more = float("inf")
    last_error = float("-inf")

    def inbox_due():
        period = _SAFETY_PROBE_SECONDS if observing.is_set() else _NO_WATCH_PROBE_SECONDS
        planned = min(last_inbox + period, inbox_more)
        return max(block_inbox, 0.0 if _inbox_changed.is_set() else planned)

    def jobs_due():
        return max(block_jobs, 0.0 if _jobs_changed.is_set() else jobs_after)

    def delayed(exc):
        nonlocal last_error
        tick = time.monotonic()
        if tick - last_error >= 300:
            last_error = tick
            _log.warning("Local AI event intake delayed (%s)", type(exc).__name__)
        return tick + _FAILED_RETRY_SECONDS

    try:
        while not _stop.is_set():
            # Clear this pulse, not the causes. Publications during a scan
            # remain pending for the next pass.
            _wake.clear()
            if time.monotonic() >= inbox_due():
                _inbox_changed.clear()
                try:
                    more = _drain_inbox()
                    last_inbox = time.monotonic()
                    block_inbox = last_inbox + _BACKLOG_DELAY_SECONDS
                    inbox_more = block_inbox if more else float("inf")
                except Exception as exc:
                    block_inbox = inbox_more = delayed(exc)
            if time.monotonic() >= jobs_due():
                _jobs_changed.clear()
                try:
                    delay = _frame_job_delay()
                    tick = time.monotonic()
                    jobs_after, block_jobs = tick + delay, tick + _BACKLOG_DELAY_SECONDS
                except Exception as exc:
                    jobs_after = block_jobs = delayed(exc)
            tick = time.monotonic()
            if tick >= reconciler.scan_after:
                try:
                    with SessionLocal() as db:
                        reconciler.step(db, now=events.now_utc(), monotonic=tick)
                except Exception as exc:
                    reconciler.scan_after = delayed(exc)
            until = min(inbox_due(), jobs_due(), reconciler.scan_after)
            _wake.wait(max(0, until - time.monotonic()))
    finally:
        observer_stop.set()
        if observer is not None:
            observer.join(timeout=1.2)
        reconciler.close()


def start():
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_work, name="ai-event-history", daemon=True)
        _thread.start()


def stop():
    _stop.set()
    _wake.set()
    if _thread is not None:
        _thread.join(timeout=2)
