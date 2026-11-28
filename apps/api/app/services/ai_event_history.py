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
from sqlalchemy import and_, or_

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.services import camera_alert_episodes as episodes, camera_events as events
from app.services.ai_recording import ai_policy_supported
from app.services.ai_rule_frame import jpeg_size
from app.services.archive_timing import segment_end_sql, segment_interval
from app.services.camera_event_frame_work import ARCHIVE, ARCHIVE_RETRY_SECONDS, DELETE, FRAME_WORK_CATEGORY, LEGACY_LINK
from app.services.recording_schedule import alerts_allowed
from app.services.timezone_contract import storage_naive_utc_to_aware_utc

ORIGIN = "nas_ai"
MAX_JPEG = 128 * 1024
OBJECTS = ("person", "vehicle", "animal")
RULE_KINDS = {"enter": "intrusion", "exit": "intrusion", "crossing": "line_crossing", "dwell": "loitering", "scene": "motion"}
_HEX = re.compile(r"[a-f0-9]{32}\Z")
_stop = threading.Event()
_thread = None
_log = logging.getLogger(__name__)
_FRAME_JOB_LIMIT = 64
_FRAME_JOB_POLL_SECONDS = 5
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
    row = AuditEvent(id=identifier, created_at=received, category=events.CATEGORY, event_type="camera." + kind,
                     severity="info", message_ru="Событие AI", message_en="AI event", target_type="camera",
                     target_id=str(camera_id), target_name=camera.name, event_metadata={
                         "origin": ORIGIN, "ai_condition": condition, "ai_rule_id": rule_id, "ai_rule_name": rule_name, "ai_scope": scope,
                         "ai_snapshot": picture_saved, "ai_notify": True, "ai_record": camera.recording_policy["mode"] == "events",
                         "ai_captured_epoch": captured,
                         "occurred_at": occurred.replace(tzinfo=timezone.utc).isoformat(), "occurrences": 1,
                         "rule_kind": RULE_KINDS.get(condition), "object_kinds": kinds,
                         "object_kind": kinds[0] if kinds else None, **admitted.metadata,
                     })
    db.add(row)
    db.flush()
    from app.services.mobile_push import wake_local

    events.auto_read_new_event(db, row, received)
    events.touch_attention(db, unread_delta=int((row.event_metadata or {}).get("ai_notify") is not False))
    db.commit()
    events.notify_change()
    wake_local()
    return True


def _work_items(db):
    return db.query(AuditEvent).filter(AuditEvent.category == FRAME_WORK_CATEGORY)


def _process_frame_jobs(db, *, now):
    """Reuse the existing bounded sweep; never decode video on the AI intake thread."""
    jobs = (_work_items(db)
            .filter(or_(and_(AuditEvent.event_type.in_((DELETE, ARCHIVE)), AuditEvent.created_at <= now),
                        AuditEvent.event_type == LEGACY_LINK))
            .order_by(AuditEvent.event_type, AuditEvent.created_at, AuditEvent.id)
            .limit(_FRAME_JOB_LIMIT).with_for_update(skip_locked=True).all())
    if not jobs:
        return
    deletion_ids = [job.target_id for job in jobs if job.event_type == DELETE]
    # The event deletion and its intent share a transaction. Never delete
    # evidence if that event is still present (e.g. a restored history).
    preserved = {row.id for row in events.event_query(db).with_entities(AuditEvent.id)
                 .filter(AuditEvent.id.in_(deletion_ids)).all()} if deletion_ids else set()
    archive = []
    for job in jobs:
        if job.event_type == ARCHIVE:
            from app.services.camera_event_frames import archive_request

            request = archive_request(job)
            if request is None or request.expires.replace(tzinfo=None) <= now:
                db.delete(job)
            elif len(archive) < 4:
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


def _work():
    last_jobs = -_FRAME_JOB_POLL_SECONDS
    reconciler = _FrameReconciliation()
    last_error = -300.0
    while not _stop.is_set():
        try:
            inbox = root() / "inbox"
            if inbox.is_dir():
                paths = []
                with os.scandir(inbox) as entries:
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
                        elif changed < time.time() - 300:
                            file.unlink(missing_ok=True)
                for path in _queued_events(paths)[:24]:
                    if _stop.is_set():
                        break
                    with SessionLocal() as db:
                        try:
                            ingest(db, path)
                        except (ValueError, FileNotFoundError):
                            pass
                    path.unlink(missing_ok=True)
            tick = time.monotonic()
            if tick - last_jobs >= _FRAME_JOB_POLL_SECONDS:
                last_jobs = tick
                with SessionLocal() as db:
                    _process_frame_jobs(db, now=events.now_utc())
            if tick >= reconciler.scan_after:
                with SessionLocal() as db:
                    reconciler.step(db, now=events.now_utc(), monotonic=tick)
        except Exception as exc:
            # A failed transaction leaves the inbox item available for retry.
            if time.monotonic() - last_error >= 300:
                last_error = time.monotonic()
                _log.warning("Local AI event intake delayed (%s)", type(exc).__name__)
        _stop.wait(1.5)
    reconciler.close()


def start():
    global _thread
    if _thread is None or not _thread.is_alive():
        _stop.clear()
        _thread = threading.Thread(target=_work, name="ai-event-history", daemon=True)
        _thread.start()


def stop():
    _stop.set()
    if _thread is not None:
        _thread.join(timeout=2)
