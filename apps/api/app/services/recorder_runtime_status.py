from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.sanitization import redact_text
from app.models.camera import Camera
from app.models.recording import RecordingJob, RecordingSegment, archive_has_last_segment, archive_latest_order
from app.services.ai_recording import ai_policy_supported, controlled_recording_configured, event_policy_supported, link_configured
from app.services.timezone_contract import TimezoneContext, format_system_iso, timezone_context, utc_now_storage

ACTIVE_JOB_STATES = {"starting", "recording", "stopping", "restarting"}
FAILED_JOB_STATES = {"error", "restarting"}
HEALTHY_NEUTRAL_JOB_STATES = {"starting", "recording", "stopping", "stopped", "idle", "disabled"}
SEGMENT_STATUS_DELETED = "deleted"
RECORDER_SOURCE = "recorder"
HEARTBEAT_STALE_SECONDS = 90
MEDIA_PROGRESS_STALE_SECONDS = 60
RECORDING_STARTING_WARNING_THRESHOLD_SECONDS = 30
MAX_RECENT_ITEMS = 50
SEGMENT_STALE_GRACE_SECONDS = 300
STALE_CURRENT_SEGMENT_REASON = "recording_segment_not_rotating"


def utc_now() -> datetime:
    return utc_now_storage()


def iso_or_none(value: datetime | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.replace(" ", "T")
        return normalized if normalized.endswith("Z") else normalized + "Z"
    return value.isoformat() + "Z"


def system_iso_or_none(value: datetime | str | None, ctx: TimezoneContext) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.removesuffix("Z"))
    return format_system_iso(value, ctx)


def timestamp_fields(name: str, value: datetime | str | None, ctx: TimezoneContext) -> dict[str, str | None]:
    return {
        name: iso_or_none(value),
        f"{name}_utc": iso_or_none(value),
        f"{name}_system": system_iso_or_none(value, ctx),
    }


def segment_timestamp_fields(
    name: str,
    value: datetime | str | None,
    ctx: TimezoneContext,
) -> dict[str, str | None]:
    return {
        **timestamp_fields(name, value, ctx),
        f"{name}_display_semantic": "storage_utc_naive",
    }


def age_seconds(value: datetime | None, now: datetime) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.removesuffix("Z"))
    elapsed = (now - value).total_seconds()
    # A materially future heartbeat/progress stamp is invalid evidence, not a
    # perpetually fresh heartbeat. Small clock/serialization skew is tolerated.
    return None if elapsed < -30 else max(0, int(elapsed))


def segment_age_seconds(segment: RecordingSegment | None, now: datetime) -> int | None:
    if segment is None or segment.started_at is None:
        return None
    return age_seconds(segment.started_at, now)


def expected_segment_duration_seconds(camera: Camera) -> int:
    return max(int(camera.segment_minutes or 5), 1) * 60


def stale_current_segment_after_seconds(camera: Camera) -> int:
    return expected_segment_duration_seconds(camera) + SEGMENT_STALE_GRACE_SECONDS


def counter_dict(rows: list[tuple[Any, int]]) -> dict[str, int]:
    return {str(key or "unknown"): int(count or 0) for key, count in rows}


def compact_error(value: str | None) -> str | None:
    if not value:
        return None
    return redact_text(value)[:500]


def read_recorder_heartbeat(db: Session) -> dict[str, Any]:
    ctx = timezone_context(db)
    try:
        # Recorder creates its heartbeat table. Preserve the caller's
        # transaction if it is absent on first startup or after recovery.
        with db.begin_nested():
            row = db.execute(text("""
                SELECT recorder_instance_id, service_status, loop_state, started_at, heartbeat_at,
                       active_jobs_count, recording_cameras_count, failed_cameras_count,
                       last_error, last_exit_code, updated_at
                FROM recorder_runtime_status
                ORDER BY CASE WHEN loop_state IN ('shutdown', 'replaced') THEN 1 ELSE 0 END,
                         heartbeat_at DESC
                LIMIT 1
                """)).mappings().first()
    except Exception as exc:
        return {
            "available": False,
            "status": "unavailable",
            "reason": "recorder_runtime_status_unavailable",
            "error": compact_error(str(exc)),
        }

    if row is None:
        return {
            "available": False,
            "status": "missing",
            "reason": "no_recorder_heartbeat",
        }
    return {
        "available": True,
        "recorder_instance_id": row.get("recorder_instance_id"),
        "service_status": row.get("service_status"),
        "loop_state": row.get("loop_state"),
        **timestamp_fields("started_at", row.get("started_at"), ctx),
        **timestamp_fields("heartbeat_at", row.get("heartbeat_at"), ctx),
        "heartbeat_raw": row.get("heartbeat_at"),
        "active_jobs_count": int(row.get("active_jobs_count") or 0),
        "recording_cameras_count": int(row.get("recording_cameras_count") or 0),
        "failed_cameras_count": int(row.get("failed_cameras_count") or 0),
        "last_error": compact_error(row.get("last_error")),
        "last_exit_code": row.get("last_exit_code"),
        **timestamp_fields("updated_at", row.get("updated_at"), ctx),
    }


def _latest_rows_by_camera(db: Session, query, model, *ordering) -> dict:
    """Rank in SQL; materialize at most one row per camera, not its history."""
    ranked = query.with_entities(
        model.id.label("row_id"),
        func.row_number().over(partition_by=model.camera_id, order_by=ordering).label("position"),
    ).order_by(None).subquery()
    rows = db.query(model).join(ranked, ranked.c.row_id == model.id).filter(ranked.c.position == 1).all()
    return {int(row.camera_id): row for row in rows}


def latest_archive_segments(db: Session, *, recorder_finalized_only=False, camera_ids=None) -> dict[int, RecordingSegment]:
    """Stop at the first eligible archive row per camera in the ordered index."""
    filters = [RecordingSegment.camera_id == Camera.id, archive_has_last_segment()]
    if recorder_finalized_only:
        filters += [
            RecordingSegment.status.in_(("finalized", "ready")), RecordingSegment.source == RECORDER_SOURCE,
            RecordingSegment.started_at.isnot(None), RecordingSegment.deleted_at.is_(None),
        ]
    chosen = (select(RecordingSegment.id).where(*filters)
              .order_by(*archive_latest_order()).limit(1).correlate(Camera).scalar_subquery())
    query = db.query(RecordingSegment).select_from(Camera).join(RecordingSegment, RecordingSegment.id == chosen)
    if recorder_finalized_only:
        query = query.filter(Camera.deleted_at.is_(None))
    if camera_ids is not None:
        query = query.filter(Camera.id.in_(tuple(camera_ids)))
    return {int(segment.camera_id): segment for segment in query.all()}


def current_recording_jobs(db: Session, instance_id: str | None = None, *, camera_ids=None) -> dict[int, RecordingJob]:
    if instance_id is None:
        heartbeat = read_recorder_heartbeat(db)
        instance_id = str(heartbeat.get("recorder_instance_id") or "") if heartbeat.get("available") else ""
    if not instance_id:
        return {}
    query = (
        db.query(RecordingJob)
        .join(Camera, Camera.id == RecordingJob.camera_id)
        .filter(
            RecordingJob.recorder_instance_id == instance_id,
            RecordingJob.source == RECORDER_SOURCE,
            RecordingJob.ownership == "KM VMS",
            Camera.deleted_at.is_(None),
        )
    )
    if camera_ids is not None:
        query = query.filter(RecordingJob.camera_id.in_(camera_ids))
    return _latest_rows_by_camera(
        db, query, RecordingJob,
        RecordingJob.started_at.desc(), RecordingJob.updated_at.desc().nullslast(), RecordingJob.id.desc(),
    )


def summarize_recorder_jobs(db: Session) -> dict[str, Any]:
    ctx = timezone_context(db)
    enabled = db.query(Camera).filter(Camera.enabled.is_(True), Camera.deleted_at.is_(None)).all()
    enabled_ids = {int(row.id) for row in enabled if row.recording_mode == "always" or controlled_recording_configured(row)}
    jobs = [job for camera_id, job in current_recording_jobs(db).items() if camera_id in enabled_ids]
    state_counts = dict(Counter(str(job.state or "unknown") for job in jobs))
    active_jobs = [
        {
            "job_id": job.id,
            "camera_id": job.camera_id,
            "camera_name": job.camera_name_snapshot,
            "state": job.state,
            "source_stream": job.source_stream,
            "recorder_instance_id": job.recorder_instance_id,
            **timestamp_fields("started_at", job.started_at, ctx),
            **timestamp_fields("stopped_at", job.stopped_at, ctx),
            "last_error": compact_error(job.last_error),
            "last_error_type": job.last_error_type,
            "last_exit_code": job.last_exit_code,
            **timestamp_fields("updated_at", job.updated_at, ctx),
        }
        for job in jobs
        if job.state in ACTIVE_JOB_STATES or job.last_error
    ]
    return {
        "state_counts": state_counts,
        "active_count": sum(state_counts.get(state, 0) for state in ACTIVE_JOB_STATES),
        "failed_count": sum(state_counts.get(state, 0) for state in FAILED_JOB_STATES),
        "recent_jobs": active_jobs[:MAX_RECENT_ITEMS],
    }


def list_camera_recording_states(db: Session, *, camera_ids=None, include_finalized_history=True) -> list[dict[str, Any]]:
    ctx = timezone_context(db)
    cameras_query = db.query(Camera).filter(Camera.deleted_at.is_(None))
    if camera_ids is not None:
        cameras_query = cameras_query.filter(Camera.id.in_(camera_ids))
    cameras = cameras_query.order_by(Camera.id.asc()).all()
    now = utc_now()
    heartbeat = read_recorder_heartbeat(db)
    heartbeat_instance_id = str(heartbeat.get("recorder_instance_id") or "")
    heartbeat_age = age_seconds(heartbeat.get("heartbeat_raw"), now) if heartbeat.get("available") else None
    heartbeat_current = bool(
        heartbeat.get("available")
        and heartbeat_instance_id
        and heartbeat_age is not None
        and heartbeat_age <= HEARTBEAT_STALE_SECONDS
        and str(heartbeat.get("loop_state") or "") not in {"shutdown", "replaced"}
    )
    latest_jobs = current_recording_jobs(db, heartbeat_instance_id, camera_ids=camera_ids)

    writing_query = (
        db.query(RecordingSegment)
        .join(Camera, Camera.id == RecordingSegment.camera_id)
        .filter(
            Camera.deleted_at.is_(None),
            RecordingSegment.status == "writing",
            RecordingSegment.source == RECORDER_SOURCE,
            RecordingSegment.started_at.isnot(None),
            RecordingSegment.deleted_at.is_(None),
        )
    )
    if camera_ids is not None:
        writing_query = writing_query.filter(RecordingSegment.camera_id.in_(camera_ids))
    writing_segments = _latest_rows_by_camera(
        db, writing_query, RecordingSegment, RecordingSegment.started_at.desc(), RecordingSegment.id.desc(),
    )

    finalized_segments = {}
    if include_finalized_history:
        finalized_segments = latest_archive_segments(db, recorder_finalized_only=True, camera_ids=camera_ids)

    rows = []
    for camera in cameras:
        job = latest_jobs.get(camera.id)
        current_segment = writing_segments.get(camera.id)
        latest_finalized_segment = finalized_segments.get(camera.id)
        job_state = job.state if job else None
        event_configured = event_policy_supported(camera)
        ai_configured = ai_policy_supported(camera)
        linked_configured = link_configured(camera)
        controlled = controlled_recording_configured(camera)
        control = (camera.recording_signal_state or {}).get("recorder") if controlled else None
        if control and (not heartbeat_current or control.get("instance") != heartbeat_instance_id
                        or control.get("policy_revision") != camera.recording_policy.get("revision")):
            control = None
        recording_expected = bool(camera.enabled and (
            (bool(control and control.get("request")) or job_state in ACTIVE_JOB_STATES)
            if controlled else camera.recording_mode == "always"))
        # A process attempt has a stable UTC start time. Do not use heartbeat or
        # mutable job.updated_at as a clock that could keep extending the grace.
        startup_started_at = job.started_at if job and job_state in {"starting", "recording"} else (
            camera.updated_at or camera.created_at if camera.status in {"created", "enabled"} else None
        )
        startup_elapsed = age_seconds(startup_started_at, now) if startup_started_at else None
        job_last_error = compact_error(job.last_error) if job else None
        camera_last_error = compact_error(camera.last_error)
        expected_segment_seconds = expected_segment_duration_seconds(camera)
        stale_after_seconds = stale_current_segment_after_seconds(camera)
        current_segment_age = segment_age_seconds(current_segment, now)
        media_progress_at = current_segment.media_progress_at if current_segment else None
        media_progress_age = age_seconds(media_progress_at, now) if media_progress_at else None
        latest_finalized_time = (
            latest_finalized_segment.finalized_at
            or latest_finalized_segment.ended_at
            or latest_finalized_segment.started_at
            if latest_finalized_segment
            else None
        )
        latest_finalized_age = age_seconds(latest_finalized_time, now) if latest_finalized_time else None
        current_instance_matches = bool(
            job
            and heartbeat_current
            and heartbeat_instance_id
            and str(job.recorder_instance_id or "") == heartbeat_instance_id
        )
        current_segment_matches_job = bool(
            job
            and current_segment
            and current_segment.job_id
            and str(current_segment.job_id) == str(job.id)
        )
        ongoing_media_progress = bool(
            current_segment
            and int(current_segment.size_bytes or 0) > 0
            and media_progress_age is not None
            and media_progress_age <= MEDIA_PROGRESS_STALE_SECONDS
        )
        stale_current_segment = bool(
            job_state == "recording"
            and current_segment is not None
            and (
                (current_segment_age is not None and current_segment_age > stale_after_seconds)
                or (media_progress_age is not None and media_progress_age > MEDIA_PROGRESS_STALE_SECONDS)
            )
        )
        confirmed_recording = bool(
            job_state == "recording"
            and current_instance_matches
            and current_segment_matches_job
            and ongoing_media_progress
            and not stale_current_segment
        )
        has_healthy_current_job = job_state in HEALTHY_NEUTRAL_JOB_STATES
        current_failure = (
            job_state in FAILED_JOB_STATES
            or (job_state not in HEALTHY_NEUTRAL_JOB_STATES and bool(job_last_error))
            or (not has_healthy_current_job and (camera.status == "error" or bool(camera_last_error)))
        )
        reason_codes: list[str] = []
        if job_state in ACTIVE_JOB_STATES and not heartbeat_current:
            reason_codes.append("recorder_heartbeat_stale")
        elif job_state in ACTIVE_JOB_STATES and not current_instance_matches:
            reason_codes.append("recorder_instance_mismatch")
        if job_state == "recording" and not current_segment_matches_job:
            reason_codes.append("current_segment_job_mismatch")
        elif job_state == "recording" and not ongoing_media_progress:
            reason_codes.append("recording_media_progress_missing_or_stale")
        if stale_current_segment:
            reason_codes.append(STALE_CURRENT_SEGMENT_REASON)
        if job_state == "restarting":
            recording_health = "retrying"
        elif current_failure:
            recording_health = "failed"
        elif stale_current_segment:
            recording_health = "degraded"
        elif confirmed_recording:
            recording_health = "recording"
        elif job_state in {"starting", "recording"}:
            recording_health = "starting"
        else:
            recording_health = "unknown"
        rows.append({
            "camera_id": camera.id,
            "camera_name": camera.name,
            "enabled": bool(camera.enabled),
            "recording_mode": camera.recording_mode,
            "recording_expected": recording_expected,
            "event_policy_configured": event_configured,
            "ai_policy_configured": ai_configured,
            "linked_policy_configured": linked_configured,
            "controlled_policy_configured": controlled,
            "event_control": control,
            "camera_status": camera.status,
            "camera_last_error": camera_last_error,
            "job_state": job_state,
            "job_id": job.id if job else None,
            "recorder_instance_id": job.recorder_instance_id if job else None,
            "current_recorder_instance_id": heartbeat_instance_id or None,
            "heartbeat_current": heartbeat_current,
            "heartbeat_age_seconds": heartbeat_age,
            **timestamp_fields("job_updated_at", job.updated_at if job else None, ctx),
            "last_exit_code": job.last_exit_code if job else None,
            "last_error": job_last_error,
            "current_failure": bool(current_failure),
            "stale_error_ignored": bool((job_last_error or camera_last_error) and not current_failure),
            "confirmed_recording": confirmed_recording,
            "recording_health": recording_health,
            "recording_health_reason_codes": reason_codes,
            "recording_startup_elapsed_seconds": startup_elapsed,
            "recording_startup_warning_after_seconds": RECORDING_STARTING_WARNING_THRESHOLD_SECONDS,
            "current_segment_started_at": iso_or_none(current_segment.started_at if current_segment else None),
            "current_segment_started_at_system": format_system_iso(current_segment.started_at, ctx) if current_segment else None,
            "current_segment_age_seconds": current_segment_age,
            "current_segment_id": int(current_segment.id) if current_segment else None,
            "recording_container_format": (
                current_segment.container_format
                if current_segment is not None and current_segment.container_format in {"mkv", "mp4"}
                else None
            ),
            "current_segment_job_id": current_segment.job_id if current_segment else None,
            "current_segment_size_bytes": int(current_segment.size_bytes or 0) if current_segment else 0,
            "media_progress_at": iso_or_none(media_progress_at),
            "media_progress_age_seconds": media_progress_age,
            "media_progress_stale_after_seconds": MEDIA_PROGRESS_STALE_SECONDS,
            "ongoing_media_progress": ongoing_media_progress,
            "expected_segment_duration_seconds": expected_segment_seconds,
            "stale_current_segment_after_seconds": stale_after_seconds,
            "stale_current_segment": stale_current_segment,
            "stale_current_segment_reason": STALE_CURRENT_SEGMENT_REASON if stale_current_segment else None,
            "latest_finalized_segment_time": iso_or_none(latest_finalized_time),
            "latest_finalized_segment_age_seconds": latest_finalized_age,
        })
    return rows


def summarize_recorder_segments(db: Session, now: datetime) -> dict[str, Any]:
    ctx = timezone_context(db)
    status_counts = counter_dict(db.query(RecordingSegment.status, func.count(RecordingSegment.id)).group_by(RecordingSegment.status).all())
    integrity_counts = counter_dict(
        db.query(RecordingSegment.integrity_status, func.count(RecordingSegment.id)).group_by(RecordingSegment.integrity_status).all()
    )
    last_segment = (
        db.query(RecordingSegment)
        .filter(RecordingSegment.status != SEGMENT_STATUS_DELETED)
        .order_by(
            RecordingSegment.finalized_at.desc().nullslast(),
            RecordingSegment.ended_at.desc().nullslast(),
            RecordingSegment.started_at.desc(),
        )
        .first()
    )
    deletion_rows = (
        db.query(RecordingSegment.deletion_source, RecordingSegment.deletion_reason, func.count(RecordingSegment.id))
        .filter(RecordingSegment.status == SEGMENT_STATUS_DELETED)
        .group_by(RecordingSegment.deletion_source, RecordingSegment.deletion_reason)
        .all()
    )
    deletion_summary = [
        {
            "deletion_source": source or "unknown",
            "deletion_reason": reason or "unknown",
            "count": int(count or 0),
        }
        for source, reason, count in deletion_rows
    ]
    last_time = None
    if last_segment:
        last_time = last_segment.finalized_at or last_segment.ended_at or last_segment.started_at
    return {
        "status_counts": status_counts,
        "integrity_status_counts": integrity_counts,
        **segment_timestamp_fields("last_segment_time", last_time, ctx),
        "last_segment_age_seconds": age_seconds(last_time, now),
        "last_segment": {
            "segment_id": last_segment.id,
            "camera_id": last_segment.camera_id,
            "status": last_segment.status,
            "size_bytes": int(last_segment.size_bytes or 0),
            "timestamp_display_semantic": "storage_utc_naive",
            **segment_timestamp_fields("started_at", last_segment.started_at, ctx),
            **segment_timestamp_fields("ended_at", last_segment.ended_at, ctx),
            **segment_timestamp_fields("finalized_at", last_segment.finalized_at, ctx),
        }
        if last_segment
        else None,
        "deletion_summary": deletion_summary,
    }
