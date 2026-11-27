"""One archive choice for event history, workspace feeds and mobile handoffs."""

from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath

from sqlalchemy import and_, or_

from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import RecordingJob, RecordingSegment
from app.core.permissions import user_has_permission
from app.services.timezone_contract import format_storage_utc_iso, storage_utc_to_system, timezone_context

LEAD = timedelta(seconds=5)
# Allow the writer to connect and acquire its first keyframe in event-only mode.
# A later file is only a candidate when its own recorder job began with the event.
LATE_START = timedelta(seconds=12)
MAX_LEAD_FILES = 8


def _utc(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed


def _same_file(a, b):
    return (a["segment_id"], a["archive_root_id"]) == (b["segment_id"], b["archive_root_id"])


def choose_event_files(instant, event_file, lookup, lead_starts=None):
    """Return a lead-in only when its consecutive files actually reach the event."""
    wanted = instant - LEAD

    def chain_at(point):
        first = lookup(point)
        if not first:
            return None
        chain = [first]
        while not _same_file(chain[-1], event_file) and len(chain) < MAX_LEAD_FILES:
            boundary = _utc(chain[-1]["file_end"])
            if boundary > instant:
                break
            following = lookup(boundary)
            if not following or any(_same_file(following, old) for old in chain):
                break
            if _utc(following["file_end"]) <= boundary:
                break
            chain.append(following)
        if _same_file(chain[-1], event_file):
            return point, chain
        return None

    lead = chain_at(wanted)
    if lead:
        return lead
    if lead_starts is not None:
        # T-5 can fall in a gap just before several consecutive short files.
        # Keep the available lead without bridging an actual break in video.
        for point in lead_starts(wanted, _utc(event_file["file_start"])):
            lead = chain_at(point)
            if lead:
                return lead
    # If the earlier file cannot reach the event, begin in the proved file,
    # not in an unrelated recording that happened to cover five seconds before.
    start = max(wanted, _utc(event_file["file_start"]))
    file = {**event_file, "offset_sec": max(0, (start - _utc(event_file["file_start"])).total_seconds())}
    return start, [file]


def _writing_near_event(db, camera, instant, related_jobs):
    from app.services.camera_events import now_utc
    from app.services.recorder_runtime_status import list_camera_recording_states

    if not camera.enabled or camera.deleted_at is not None:
        return False
    if now_utc() - instant > timedelta(minutes=max(1, camera.segment_minutes or 5) + 2):
        return False
    states = list_camera_recording_states(db, camera_ids=[camera.id], include_finalized_history=False)
    proof = states[0] if states else {}
    if not proof.get("heartbeat_current") or proof.get("stale_current_segment"):
        return False
    current = db.get(RecordingSegment, proof["current_segment_id"]) if proof.get("current_segment_id") else None
    if not (current and current.camera_id == camera.id and current.deleted_at is None
            and current.status == "writing" and current.source == "recorder" and current.ownership == "KM VMS"
            and current.started_at):
        return False
    return current.started_at <= instant or current.job_id in related_jobs


def _event_trigger_jobs(db, camera_id, event, instant):
    """A nearby writer startup alone cannot prove why it started."""
    source = "ai" if event.get("ai") else "camera"
    try:
        earliest = instant if source == "ai" else _utc(event.get("received_at") or event["occurred_at"])
        latest = _utc(event["state_observed_at"]) if event.get("state_observed_at") else earliest
        latest = min(max(earliest, latest), earliest + LATE_START)
    except (KeyError, AttributeError, TypeError, ValueError):
        return set(), instant + LATE_START
    # A scan may consume multiple pulses from the *same* incident before the
    # writer can start. The opening and last accepted pulse bound that incident.
    lo = earliest.replace(tzinfo=timezone.utc).timestamp()
    hi = latest.replace(tzinfo=timezone.utc).timestamp()
    metadata = AuditEvent.event_metadata
    value = metadata["recording_trigger_at"].as_float()
    rows = db.query(metadata).filter(
        AuditEvent.category == "recorder",
        AuditEvent.target_type == "camera", AuditEvent.target_id == str(camera_id),
        AuditEvent.created_at >= earliest - timedelta(seconds=1),
        AuditEvent.created_at <= latest + LATE_START,
        metadata["recording_trigger_source"].as_string() == source,
        # Capture floats cross a datetime/JSON boundary at microsecond
        # precision; allow only that rounding, not a neighbouring trigger.
        value >= lo - .000001,
        or_(and_(AuditEvent.event_type == "recorder.camera_started", value <= hi + .000001),
            # A group receipt belongs to this opening, not just any later
            # activity from this camera in its alert-suppression window.
            and_(AuditEvent.event_type == "recorder.group_trigger", value <= lo + .000001)),
    ).all()
    jobs = {metadata["recording_job_id"] for (metadata,) in rows if isinstance(metadata.get("recording_job_id"), str)}
    return jobs, max(instant, earliest) + LATE_START


def late_event_segments(query, camera_id, instant, related_jobs, late_end):
    return query.join(RecordingJob, RecordingSegment.job_id == RecordingJob.id).filter(
        RecordingSegment.camera_id == camera_id, RecordingJob.camera_id == camera_id,
        RecordingSegment.started_at > instant, RecordingSegment.started_at <= late_end,
        RecordingJob.id.in_(related_jobs),
        RecordingSegment.source == "recorder", RecordingSegment.ownership == "KM VMS",
        RecordingJob.source == "recorder", RecordingJob.ownership == "KM VMS")


def event_archive_absence(db, camera_id, instant, related_jobs, late_end, *playbacks):
    if any(value.get("availability_status") in {"root_unavailable", "root_unresolved"} for value in playbacks):
        return "storage_unavailable"
    from app.services.ai_event_history import _link_recordings

    covering = _link_recordings(db, [(camera_id, instant, "event")]).get("event")
    if covering is not None:
        return "deleted" if covering[1] else "unavailable"
    # A segment created just after the trigger is only evidence if its own
    # recording job also began at that event (e.g. the Economical profile).
    if not related_jobs:
        return "unavailable"
    late = (late_event_segments(db.query(RecordingSegment), camera_id, instant, related_jobs, late_end)
            .filter(RecordingSegment.finalized_at.isnot(None),
                    RecordingSegment.status.in_(("ready", "finalized", "deleted")))
            .order_by(RecordingSegment.deleted_at.is_(None).desc(), RecordingSegment.started_at.asc())
            .first())
    return "deleted" if late and (late.deleted_at is not None or late.status == "deleted") else "unavailable"


def workspace_event_target(db, user, event, *, include_clip=False):
    from app.routers.chronology import _finalized_segments_query, event_playback, event_recording_playback

    try:
        stamp = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return {"state": "unavailable"}
        instant = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    except (KeyError, AttributeError, TypeError, ValueError):
        return {"state": "unavailable"}
    camera = db.get(Camera, event["camera_id"]) if event.get("camera_id") and not event.get("source_ambiguous") else None
    if camera is None:
        return {"state": "unavailable"}

    unavailable = []
    ctx = timezone_context(db)

    def lookup(at, *, exact=None):
        play = (event_playback(db, camera.id, at, ctx) if exact is None
                else event_recording_playback(db, camera.id, at, ctx, exact))
        if play.get("availability_status") and not play.get("has_video"):
            unavailable.append(play)
        return play if play.get("has_video") else None

    def lead_starts(after, before):
        if before <= after:
            return []
        rows = (_finalized_segments_query(db).with_entities(RecordingSegment.started_at)
                .filter(RecordingSegment.camera_id == camera.id, RecordingSegment.started_at > after,
                        RecordingSegment.started_at < before).distinct().order_by(RecordingSegment.started_at)
                .limit(MAX_LEAD_FILES).all())
        return [start for (start,) in rows]

    at_event = lookup(instant)
    if at_event:
        start, chain = choose_event_files(instant, at_event, lookup, lead_starts)
    else:
        # Economical recording starts after a trigger. Look only at fresh
        # recorder jobs on this camera in a bounded window, not the arbitrary
        # next recording (which could be from another incident).
        related_jobs, late_end = _event_trigger_jobs(db, camera.id, event, instant)
        candidates = (late_event_segments(_finalized_segments_query(db), camera.id, instant, related_jobs, late_end)
                      .order_by(RecordingSegment.started_at.asc(), RecordingSegment.id.asc()).limit(MAX_LEAD_FILES).all()) if related_jobs else []
        start, chain = None, []
        for segment in candidates:
            match = lookup(segment.started_at, exact=segment)
            if match and match["segment_id"] == segment.id:
                start, chain = segment.started_at, [match]
                break
        if not chain:
            return {"state": "pending" if _writing_near_event(db, camera, instant, related_jobs)
                    else event_archive_absence(db, camera.id, instant, related_jobs, late_end, *unavailable)}

    # The browser can seek to milliseconds even though its labels show
    # seconds. Do not floor the start of a segment into the preceding gap.
    millisecond = start + timedelta(microseconds=(-start.microsecond) % 1000)
    if millisecond >= _utc(chain[0]["file_end"]):
        millisecond = start
    result = {
        "state": "ready", "camera_id": camera.id, "camera_name": event["camera_name"],
        "timestamp_utc": format_storage_utc_iso(millisecond),
        "timestamp_system": storage_utc_to_system(millisecond, ctx).replace(tzinfo=None).isoformat(timespec="milliseconds"),
        # Timeline clients need the first proven file even when their handoff
        # does not include the full chain used by the Recordings page.
        "playback_ref": chain[0]["playback_ref"],
        "segments": [{
            "segment_id": file["segment_id"], "archive_root_id": file["archive_root_id"],
            "recording_ref": file["playback_ref"], "filename": PurePosixPath(file["rel_path"]).name,
            "offset_sec": file["offset_sec"],
        } for file in chain],
    }
    if include_clip and event.get("ai") and user_has_permission(user.role, "export_recordings"):
        end = min(_utc(chain[-1]["file_end"]), max(instant, start) + timedelta(seconds=20))
        if end > millisecond:
            result["clip"] = {"camera_id": camera.id, "start_ts": millisecond.replace(tzinfo=timezone.utc).isoformat(),
                              "end_ts": end.replace(tzinfo=timezone.utc).isoformat()}
    if include_clip:
        # Pre-UTC clients parsed only whole local seconds. A round down may
        # land in a gap at the beginning of an Economical segment.
        legacy = millisecond.replace(microsecond=0)
        if legacy < _utc(chain[0]["file_start"]) and legacy + timedelta(seconds=1) < _utc(chain[0]["file_end"]):
            legacy += timedelta(seconds=1)
        result["timestamp_system"] = storage_utc_to_system(legacy, ctx).replace(tzinfo=None).isoformat(timespec="seconds")
    return result
