from __future__ import annotations

from collections import Counter
from datetime import datetime
import re
from typing import Any

from sqlalchemy.orm import Session

from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.services.camera_archive_placement import ARCHIVE_TARGET_FAILURES, current_default_id, storage_route_evidence
from app.services.camera_source_health import build_source_issues, fresh, is_video_network_failure
from app.services.live_engine import manager as live_manager
from app.services.retention_automation import auto_free_runtime_status, retention_runtime_status
from app.services.recorder_runtime_status import (
    ACTIVE_JOB_STATES,
    HEARTBEAT_STALE_SECONDS,
    RECORDING_STARTING_WARNING_THRESHOLD_SECONDS,
    SEGMENT_STATUS_DELETED,
    STALE_CURRENT_SEGMENT_REASON,
    age_seconds as _age_seconds,
    stale_current_segment_after_seconds as _stale_current_segment_after_seconds,
    iso_or_none as _iso,
    list_camera_recording_states as _camera_recording_states,
    latest_archive_segments,
    read_recorder_heartbeat as _read_heartbeat,
    summarize_recorder_jobs as _job_summary,
    summarize_recorder_segments as _segment_summary,
    utc_now as _utc_now,
)
from app.services.storage_monitoring import build_lightweight_storage_monitoring_summary
from app.services.timezone_contract import format_system_iso, timezone_context, timezone_metadata

SEVERITIES = ("ok", "warning", "error", "unknown")
LIVE_STARTING_WARNING_THRESHOLD_SECONDS = 30
SAFE_REASON_CODES = {
    *ARCHIVE_TARGET_FAILURES,
    "camera_archive_failover", "camera_archive_no_destination",
    "disabled",
    "no_evidence",
    "recorder_heartbeat_stale",
    "recording_failed",
    "recording_stale",
    "recording_starting",
    "recording_start_timeout",
    "recording_no_active_job",
    "recording_unconfirmed",
    "recording_segment_not_rotating",
    "live_failed",
    "live_starting",
    "live_interrupted",
    "live_recovering",
    "auth_failed",
    "resource_limit",
    "no_rtsp_url",
    "stream_stalled",
    "stream_unavailable",
    "unknown_status",
    "camera_unreachable",
    "not_applicable",
    "storage_unavailable",
    "storage_unwritable",
    "storage_unreadable",
    "storage_low_space",
    "storage_archive_root_unavailable",
    "storage_cleanup_threshold",
    "storage_critical_low_space",
    "auto_free_space_cleanup_disabled",
    "critical_low_disk_recording_suspended",
    "storage_unknown",
    "retention_never_run",
    "retention_failed",
    "retention_completed_with_warnings",
    "retention_unknown",
    "retention_policy_risk",
    "reconciliation_never_run",
    "reconciliation_failed",
    "reconciliation_problems_found",
    "cleanup_candidates_present",
    "reconciliation_unknown",
    "not_implemented",
}
RECORDING_STALE_GRACE_SECONDS = 60
LOW_SPACE_WARNING_PERCENT = 10.0
RETENTION_SUCCESS_STATUSES = {"ok", "completed", "success", "completed_successfully", "succeeded"}
RETENTION_WARNING_STATUSES = {
    "completed_with_warnings",
    "skipped_concurrent",
    "warning",
    "warnings",
    "partial",
    "blocked",
    "cancelled",
    "interrupted",
}
RETENTION_FAILURE_STATUSES = {"failed", "error"}
RETENTION_NO_EVIDENCE_STATUSES = {"", "never_run", "not_run", "none", "null"}


def _severity_rank(value: str) -> int:
    return {"ok": 0, "unknown": 1, "warning": 2, "error": 3}.get(value, 1)


def _rollup(values: list[str]) -> str:
    if not values:
        return "unknown"
    return max(values, key=_severity_rank)


def _count_by_severity(items: list[dict[str, Any]]) -> dict[str, int]:
    counts = Counter(str(item.get("severity") or "unknown") for item in items)
    return {f"{severity}_count": int(counts.get(severity, 0)) for severity in SEVERITIES}


def _safe_reason_from_error(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.lower()
    if normalized in SAFE_REASON_CODES:
        return normalized
    if any(part in normalized for part in ("unauthorized", "forbidden", "authentication failed")) or re.search(
        r"(?:server returned|(?:http|rtsp)(?:/\d(?:\.\d)?)?|failed:?)\s+(?:401|403)\b", normalized
    ):
        return "auth_failed"
    if "rtsp" in normalized or "connect" in normalized or "timeout" in normalized or "unreachable" in normalized:
        return "camera_unreachable"
    if "stream" in normalized:
        return "stream_unavailable"
    return "unknown_status"


def _append_reason(reasons: list[str], reason: str | None) -> None:
    if reason and reason in SAFE_REASON_CODES and reason not in reasons:
        reasons.append(reason)


def _recording_stale_threshold(camera: Camera) -> int:
    return _stale_current_segment_after_seconds(camera)


def _latest_segment_by_camera(db: Session, now: datetime, ctx) -> dict[int, dict[str, Any]]:
    rows = latest_archive_segments(db).values()
    result: dict[int, dict[str, Any]] = {}
    for segment in rows:
        last_time = segment.finalized_at or segment.ended_at or segment.started_at
        result[segment.camera_id] = {
            "last_segment_time": _iso(last_time),
            "last_segment_time_utc": _iso(last_time),
            "last_segment_time_system": format_system_iso(last_time, ctx),
            "last_segment_time_display_semantic": "storage_utc_naive",
            "last_segment_age_seconds": _age_seconds(last_time, now),
        }
    return result


def _safe_live_items() -> list[dict[str, Any]]:
    return live_manager.status()


def _live_reason_and_severity(item: dict[str, Any] | None, expected: bool) -> tuple[str, list[str], str | None]:
    if item is None:
        if expected:
            return "unknown", ["no_evidence"], None
        return "ok", ["not_applicable"], None

    status = str(item.get("status") or "unknown")
    running = bool(item.get("running"))
    ready = bool(item.get("ready"))
    failure = item.get("failure_reason") or item.get("fallback_reason") or item.get("last_error")
    safe_failure_reason = _safe_reason_from_error(str(failure)) if failure else None
    reasons: list[str] = []

    if ready and running:
        return "ok", [], None
    if status in {"failed", "error"} or failure:
        _append_reason(reasons, "live_failed")
        if item.get("ever_ready"):
            _append_reason(reasons, "live_interrupted")
        if item.get("next_retry_at"):
            _append_reason(reasons, "live_recovering")
        _append_reason(reasons, safe_failure_reason)
        return "error", reasons, safe_failure_reason
    if status in {"starting", "restarting"} or (running and not ready):
        elapsed = item.get("startup_elapsed_seconds")
        try:
            elapsed_seconds = float(elapsed)
        except (TypeError, ValueError):
            elapsed_seconds = None
        if elapsed_seconds is not None and elapsed_seconds >= LIVE_STARTING_WARNING_THRESHOLD_SECONDS:
            _append_reason(reasons, "live_starting")
            return "warning", reasons, safe_failure_reason
        return "ok", ["not_applicable"], None
    _append_reason(reasons, "unknown_status")
    return "unknown", reasons, safe_failure_reason


def _build_live_domain(cameras: list[Camera]) -> tuple[dict[str, Any], dict[int, dict[str, Any]]]:
    raw_items = _safe_live_items()
    # The direct Live status still reports playback failure to its viewer.
    # A deliberately disabled camera does not raise a global incident.
    active_camera_ids = {int(camera.id) for camera in cameras if camera.enabled}
    by_key = {
        (int(item.get("camera_id")), str(item.get("stream") or "")): item
        for item in raw_items
        if item.get("camera_id") is not None and int(item.get("camera_id")) in active_camera_ids
        and not (item.get("viewer_managed") and int(item.get("viewers") or 0) == 0)
    }
    expected_keys = set(by_key)
    camera_names = {int(camera.id): camera.name for camera in cameras}
    keys = sorted(expected_keys | set(by_key.keys()))
    items: list[dict[str, Any]] = []
    by_camera: dict[int, dict[str, Any]] = {}

    measured_at = _utc_now()
    for camera_id, stream in keys:
        item = by_key.get((camera_id, stream))
        severity, reasons, safe_failure_reason = _live_reason_and_severity(item, (camera_id, stream) in expected_keys)
        link_evidence = None
        if item:
            if ((item.get("running") and item.get("ready") and (
                    fresh(item.get("last_segment_at"), measured_at, 45)
                    or fresh(item.get("last_ffmpeg_progress_at"), measured_at, 45)))
                    or (safe_failure_reason == "auth_failed" and fresh(item.get("state_changed_at"), measured_at))):
                link_evidence = "reachable"
            elif (severity == "error" and fresh(item.get("state_changed_at"), measured_at)
                    and is_video_network_failure(item.get("failure_reason"), item.get("last_error"))):
                link_evidence = "network_failure"
        safe_item = {
            "camera_id": camera_id,
            "camera_name": camera_names.get(camera_id),
            "stream": stream,
            "state": str(item.get("status") or "unknown") if item else "unknown",
            "ready": bool(item.get("ready")) if item else False,
            "running": bool(item.get("running")) if item else False,
            "viewer_count": int(item.get("viewers") or 0) if item else 0,
            "severity": severity,
            "reason_codes": reasons,
            "safe_failure_reason": safe_failure_reason,
            "startup_age_seconds": item.get("startup_elapsed_seconds") if item else None,
            "next_retry_at": item.get("next_retry_at") if item and isinstance(item.get("next_retry_at"), (int, float)) else None,
            "retry_count": int(item.get("retry_count") or 0) if item else 0,
            "ever_ready": bool(item.get("ever_ready")) if item else False,
            "link_evidence": link_evidence,
        }
        items.append(safe_item)
        current = by_camera.get(camera_id)
        if current is None or _severity_rank(safe_item["severity"]) > _severity_rank(current["severity"]):
            by_camera[camera_id] = safe_item

    counts = _count_by_severity(items)
    summary = {
        "active_streams_count": sum(1 for item in items if item.get("running")),
        "ready_streams_count": sum(1 for item in items if item.get("ready")),
        "failed_streams_count": counts["error_count"],
        "starting_streams_count": sum(1 for item in items if "live_starting" in item.get("reason_codes", [])),
        "unknown_streams_count": counts["unknown_count"],
        "viewer_count": sum(int(item.get("viewer_count") or 0) for item in items),
        **counts,
    }
    return {"severity": _rollup([item["severity"] for item in items]), "summary": summary, "items": items}, by_camera


def _build_recorder_domain(db: Session, now: datetime, ctx, *, overview=False) -> tuple[dict[str, Any], list[dict[str, Any]], dict[int, dict[str, Any]]]:
    heartbeat = _read_heartbeat(db)
    heartbeat_age_seconds = _age_seconds(heartbeat.get("heartbeat_raw"), now) if heartbeat.get("available") else None
    if "heartbeat_raw" in heartbeat:
        heartbeat = {key: value for key, value in heartbeat.items() if key != "heartbeat_raw"}
    job_summary = _job_summary(db)
    camera_states = (_camera_recording_states(db, include_finalized_history=False)
                     if overview else _camera_recording_states(db))
    segment_summary = {} if overview else _segment_summary(db, now)

    reasons: list[str] = []
    if not heartbeat.get("available"):
        _append_reason(reasons, "no_evidence")
        severity = "unknown"
    elif heartbeat_age_seconds is None or heartbeat_age_seconds > HEARTBEAT_STALE_SECONDS:
        _append_reason(reasons, "recorder_heartbeat_stale")
        severity = "error" if int(job_summary.get("active_count") or 0) > 0 else "unknown"
    elif heartbeat.get("service_status") in {"error", "failed", "unavailable"}:
        _append_reason(reasons, "recording_failed")
        severity = "error"
    elif heartbeat.get("service_status") == "degraded" or int(job_summary.get("failed_count") or 0) > 0:
        _append_reason(reasons, "recording_failed")
        severity = "warning"
    else:
        severity = "ok"

    states_by_camera = {int(item["camera_id"]): item for item in camera_states}
    summary = {
        "running_jobs": int(job_summary.get("active_count") or 0),
        "active_jobs_count": int(job_summary.get("active_count") or 0),
        "recording_camera_count": sum(1 for item in camera_states if item.get("confirmed_recording")),
        "failed_camera_count": sum(1 for item in camera_states if item.get("current_failure")),
        "retrying_camera_count": sum(1 for item in camera_states if item.get("job_state") == "restarting"),
        "stale_camera_count": 0,
        "heartbeat_age_seconds": heartbeat_age_seconds,
        "stale_after_seconds": HEARTBEAT_STALE_SECONDS,
        "last_segment_time": segment_summary.get("last_segment_time"),
        "last_segment_time_utc": segment_summary.get("last_segment_time_utc"),
        "last_segment_time_system": segment_summary.get("last_segment_time_system"),
        "last_segment_time_display_semantic": segment_summary.get("last_segment_time_display_semantic"),
        "last_segment_age_seconds": segment_summary.get("last_segment_age_seconds"),
    }
    return {
        "health": "healthy" if severity == "ok" else severity,
        "severity": severity,
        "service_status": heartbeat.get("service_status") if heartbeat.get("available") else heartbeat.get("status"),
        "heartbeat_age_seconds": heartbeat_age_seconds,
        "stale_after_seconds": HEARTBEAT_STALE_SECONDS,
        "summary": summary,
        "safe_reason_codes": reasons,
    }, camera_states, states_by_camera


def _camera_configured_state(camera: Camera) -> str:
    if not camera.enabled:
        return "disabled"
    has_stream = bool(camera.rtsp_main_url or camera.rtsp_sub_url or camera.onvif_profile_token or camera.host)
    return "configured" if has_stream else "unknown"


def _build_camera_domain(
    db: Session,
    now: datetime,
    ctx,
    cameras: list[Camera],
    recorder_states: dict[int, dict[str, Any]],
    live_by_camera: dict[int, dict[str, Any]],
    *, overview=False,
) -> dict[str, Any]:
    segments_by_camera = {} if overview else _latest_segment_by_camera(db, now, ctx)
    items: list[dict[str, Any]] = []

    for camera in cameras:
        recorder_state = recorder_states.get(camera.id) or {}
        live_state = live_by_camera.get(camera.id)
        segment_state = segments_by_camera.get(camera.id) or {}
        reasons: list[str] = []
        configured_state = _camera_configured_state(camera)
        recording_mode = camera.recording_mode or "unknown"
        recording_enabled = recorder_state.get("recording_expected", bool(camera.enabled and recording_mode == "always"))
        event_source = (recorder_state.get("event_control") or {}).get("source_status")
        job_state = recorder_state.get("job_state")
        current_failure = bool(recorder_state.get("current_failure"))
        archive_problem = recorder_state.get("camera_last_error")
        route = storage_route_evidence(camera, recorder_state)
        confirmed_recording = bool(recorder_state.get("confirmed_recording"))
        stale_current_segment = bool(recorder_state.get("stale_current_segment"))
        current_segment_age = recorder_state.get("current_segment_age_seconds")
        last_segment_age = segment_state.get("last_segment_age_seconds")
        stale_threshold = _recording_stale_threshold(camera)
        has_active_recording_job = job_state in ACTIVE_JOB_STATES
        startup_elapsed = recorder_state.get("recording_startup_elapsed_seconds")
        normal_starting = bool(
            recording_enabled and not confirmed_recording and not current_failure and not stale_current_segment
            and recorder_state.get("heartbeat_current")
            and startup_elapsed is not None
            and 0 <= startup_elapsed < RECORDING_STARTING_WARNING_THRESHOLD_SECONDS
            and (job_state in {"starting", "recording"}
                 or (not has_active_recording_job and camera.status in {"created", "enabled"}))
        )
        has_valid_current_segment = (
            recording_enabled
            and has_active_recording_job
            and confirmed_recording
            and current_segment_age is not None
            and current_segment_age <= stale_threshold
        )

        if not camera.enabled:
            severity = "ok"
            _append_reason(reasons, "disabled")
        elif configured_state != "configured":
            severity = "unknown"
            _append_reason(reasons, "no_evidence")
        elif route and route["status"] == "blocked":
            severity = "error"
            _append_reason(reasons, "camera_archive_no_destination")
            _append_reason(reasons, route["reason"])
        elif archive_problem in ARCHIVE_TARGET_FAILURES:
            severity = "error"
            _append_reason(reasons, archive_problem)
        elif current_failure:
            severity = "error"
            _append_reason(reasons, "recording_failed")
            _append_reason(reasons, _safe_reason_from_error(recorder_state.get("last_error") or recorder_state.get("camera_last_error")))
        elif recorder_state.get("linked_policy_configured") and event_source in {
            "source_unavailable", "link_cycle", "link_invalid",
        }:
            severity = "warning"
            _append_reason(reasons, "recording_link_source_unavailable")
        elif normal_starting:
            severity = "ok"
            _append_reason(reasons, "recording_starting")
        elif recording_enabled and not has_active_recording_job:
            severity = "warning"
            _append_reason(reasons, "no_evidence")
            _append_reason(reasons, "recording_no_active_job")
        elif recording_enabled and stale_current_segment:
            severity = "warning"
            _append_reason(reasons, STALE_CURRENT_SEGMENT_REASON)
            _append_reason(reasons, "recording_stale")
        elif recording_enabled and has_active_recording_job and not confirmed_recording:
            severity = "warning"
            _append_reason(reasons, "no_evidence")
            _append_reason(reasons, "recording_start_timeout" if job_state == "starting" and startup_elapsed is not None and startup_elapsed >= RECORDING_STARTING_WARNING_THRESHOLD_SECONDS else "recording_unconfirmed")
            if not recorder_state.get("heartbeat_current"):
                _append_reason(reasons, "recorder_heartbeat_stale")
        elif recording_enabled and last_segment_age is not None and last_segment_age > stale_threshold and not has_valid_current_segment:
            severity = "warning"
            _append_reason(reasons, "recording_stale")
        elif live_state and live_state.get("severity") == "error":
            severity = "error"
            _append_reason(reasons, "live_failed")
        elif live_state and live_state.get("severity") == "warning":
            severity = str(live_state.get("severity"))
            for reason in live_state.get("reason_codes") or []:
                _append_reason(reasons, reason)
        elif route:
            severity = "warning"
            _append_reason(reasons, "camera_archive_failover")
            _append_reason(reasons, route["reason"])
        else:
            severity = "ok"

        items.append(
            {
                "camera_id": camera.id,
                "name": camera.name,
                "enabled": bool(camera.enabled),
                "configured_state": configured_state,
                "recording_mode": recording_mode,
                "recording_enabled": recording_enabled,
                "event_source_status": event_source,
                "recording_state": job_state or "unknown",
                "confirmed_recording": confirmed_recording,
                "archive_route": route,
                "recording_health": recorder_state.get("recording_health") or ("degraded" if stale_current_segment else "unknown"),
                "recording_startup_elapsed_seconds": startup_elapsed,
                "recording_startup_warning_after_seconds": RECORDING_STARTING_WARNING_THRESHOLD_SECONDS,
                "live_state": (live_state or {}).get("state", "unknown"),
                "severity": severity,
                "reason_codes": reasons,
                "last_safe_error_code": _safe_reason_from_error(recorder_state.get("last_error") or recorder_state.get("camera_last_error")),
                "last_segment_time": segment_state.get("last_segment_time"),
                "last_segment_time_utc": segment_state.get("last_segment_time_utc"),
                "last_segment_time_system": segment_state.get("last_segment_time_system"),
                "last_segment_time_display_semantic": segment_state.get("last_segment_time_display_semantic"),
                "last_segment_age_seconds": last_segment_age,
                "stale_after_seconds": stale_threshold if recording_enabled else None,
                "current_segment_started_at": recorder_state.get("current_segment_started_at"),
                "current_segment_started_at_system": recorder_state.get("current_segment_started_at_system"),
                "current_segment_age_seconds": recorder_state.get("current_segment_age_seconds"),
                "expected_segment_duration_seconds": recorder_state.get("expected_segment_duration_seconds"),
                "stale_current_segment": stale_current_segment,
                "stale_current_segment_reason": recorder_state.get("stale_current_segment_reason"),
            }
        )

    counts = _count_by_severity(items)
    summary = {
        "total_count": len(items),
        "enabled_count": sum(1 for camera in cameras if camera.enabled),
        "disabled_count": sum(1 for camera in cameras if not camera.enabled),
        **counts,
    }
    return {"severity": _rollup([item["severity"] for item in items]), "summary": summary, "items": items}


def _usage_percent(capacity: dict[str, Any]) -> float | None:
    total = capacity.get("total_bytes")
    used = capacity.get("used_bytes")
    if not total or used is None:
        return None
    try:
        return round((int(used) / int(total)) * 100, 2)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _system_time(value: Any, ctx) -> str | None:
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.removesuffix("Z"))
        except ValueError:
            return None
    return format_system_iso(value, ctx)


def _storage_severity_and_reasons(summary: dict[str, Any], usage_percent: float | None) -> tuple[str, list[str]]:
    checks = _as_dict(summary.get("storage_path_checks"))
    reasons: list[str] = []
    status = str(summary.get("status") or "unknown")
    available = bool(summary.get("available"))
    readable = bool(checks.get("readable"))
    writable = bool(checks.get("writable"))
    capacity = _as_dict(summary.get("capacity"))
    policy = _as_dict(summary.get("auto_free_space_policy"))
    free_percent = None if usage_percent is None else max(0.0, 100.0 - usage_percent)

    if status == "unavailable" or not available:
        _append_reason(reasons, "storage_unavailable")
        return "error", reasons
    if not readable:
        _append_reason(reasons, "storage_unreadable")
    if not writable:
        _append_reason(reasons, "storage_unwritable")
    if policy.get("state") == "critical":
        _append_reason(reasons, "storage_critical_low_space")
        _append_reason(reasons, "critical_low_disk_recording_suspended")
        if not policy.get("auto_free_space_cleanup_enabled"):
            _append_reason(reasons, "auto_free_space_cleanup_disabled")
    elif policy.get("state") == "cleanup_threshold":
        _append_reason(reasons, "storage_cleanup_threshold")
        if not policy.get("auto_free_space_cleanup_enabled"):
            _append_reason(reasons, "auto_free_space_cleanup_disabled")
    if free_percent is not None and free_percent < LOW_SPACE_WARNING_PERCENT:
        _append_reason(reasons, "storage_low_space")
    if capacity.get("filesystem_probe_status") not in {None, "ok"}:
        _append_reason(reasons, "storage_unknown")

    if "storage_unreadable" in reasons or "storage_critical_low_space" in reasons:
        return "error", reasons
    if reasons or status == "degraded":
        return "warning", reasons
    if status == "available":
        return "ok", reasons
    _append_reason(reasons, "storage_unknown")
    return "unknown", reasons


def _build_storage_domain(storage_summary: dict[str, Any], ctx) -> dict[str, Any]:
    checks = _as_dict(storage_summary.get("storage_path_checks"))
    capacity = _as_dict(storage_summary.get("capacity"))
    policy = _as_dict(storage_summary.get("auto_free_space_policy"))
    owned = _as_dict(storage_summary.get("owned_archive"))
    reconciliation = _as_dict(storage_summary.get("reconciliation_summary"))
    usage_percent = _usage_percent(capacity)
    severity, reasons = _storage_severity_and_reasons(storage_summary, usage_percent)
    problem_counts = {
        "missing_file_count": int(reconciliation.get("missing_file_count") or 0),
        "root_unavailable_count": int(reconciliation.get("root_unavailable_count") or 0),
        "root_unresolved_count": int(reconciliation.get("root_unresolved_count") or 0),
        "invalid_path_count": int(reconciliation.get("invalid_path_count") or 0),
        "path_outside_storage_count": int(reconciliation.get("path_outside_storage_count") or 0),
        "problem_file_count": int(owned.get("kmvms_owned_problem_file_count") or 0),
    }
    # Archive fragments have their own integrity domain. Do not turn a readable,
    # writable healthy disk into an unexplained second alert for the same files.
    if severity == "warning" and not reasons and problem_counts["problem_file_count"]:
        severity = "ok"
    if problem_counts["root_unavailable_count"]:
        severity = "warning" if severity == "ok" else severity
        _append_reason(reasons, "storage_archive_root_unavailable")

    return {
        "status": "available" if severity == "ok" else str(storage_summary.get("status") or "unknown"),
        "severity": severity,
        "available": bool(storage_summary.get("available")),
        "readable": bool(checks.get("readable")),
        "writable": bool(checks.get("writable")),
        "capacity": {
            "total_bytes": capacity.get("total_bytes"),
            "used_bytes": capacity.get("used_bytes"),
            "free_bytes": capacity.get("free_bytes"),
            "available_bytes": capacity.get("available_bytes"),
            "usage_percent": usage_percent,
        },
        "auto_free_space_policy": policy,
        "namespace_status": "available" if bool(storage_summary.get("available")) else "unknown",
        "problem_counts": problem_counts,
        "summary": {
            "segments_count": owned.get("kmvms_owned_segments_count"),
            "existing_file_count": (
                int(owned.get("kmvms_owned_existing_file_count"))
                if owned.get("kmvms_owned_existing_file_count") is not None
                else None
            ),
            "missing_file_count": problem_counts["missing_file_count"],
            "root_unavailable_count": problem_counts["root_unavailable_count"],
            "root_unresolved_count": problem_counts["root_unresolved_count"],
            "problem_file_count": problem_counts["problem_file_count"],
        },
        "reason_codes": reasons,
        "evidence_status": "fresh",
        "source": "storage_monitoring_metadata_summary",
        "last_checked_at": storage_summary.get("checked_at"),
        "last_checked_at_utc": storage_summary.get("checked_at"),
        "last_checked_at_system": _system_time(storage_summary.get("checked_at"), ctx),
    }


def _retention_last_run_age_seconds(state: dict[str, Any], now: datetime) -> int | None:
    value = state.get("last_finished_at") or state.get("last_started_at")
    if not value:
        return None
    return _age_seconds(value, now)


def _normalize_retention_status(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in RETENTION_SUCCESS_STATUSES:
        return "success"
    if normalized in RETENTION_WARNING_STATUSES:
        return "warning"
    if normalized in RETENTION_FAILURE_STATUSES:
        return "failed"
    if normalized in RETENTION_NO_EVIDENCE_STATUSES:
        return "no_evidence"
    return "unknown"


def _build_retention_domain(
    db: Session,
    now: datetime,
    ctx,
    storage_summary: dict[str, Any] | None = None,
    *, include_usage: bool = True,
) -> dict[str, Any]:
    operation_status = dict((storage_summary or {}).get("storage_operations") or {})
    state = dict(operation_status.get("retention") or {}) or (
        retention_runtime_status(db) if include_usage else retention_runtime_status(db, measure_archive=False))
    free_space_state = dict(operation_status.get("auto_free_space_cleanup") or {}) or (
        auto_free_runtime_status(db) if include_usage else auto_free_runtime_status(
            db, policy=(storage_summary or {}).get("auto_free_space_policy")))
    camera_count = db.query(Camera).count()
    policy_count = db.query(Camera).filter(Camera.retention_days.isnot(None)).count()
    deleted_segments_count = (db.query(RecordingSegment).filter(RecordingSegment.status == SEGMENT_STATUS_DELETED).count()
                              if include_usage else None)
    last_status = state.get("last_status")
    normalized_status = _normalize_retention_status(last_status)
    running = bool(state.get("running"))
    enabled = state.get("enabled")
    reasons: list[str] = []

    if running:
        severity = "ok"
    elif normalized_status == "failed":
        severity = "error"
        _append_reason(reasons, "retention_failed")
    elif normalized_status == "warning":
        severity = "warning"
        _append_reason(reasons, "retention_completed_with_warnings")
    elif normalized_status == "success":
        severity = "ok"
    elif normalized_status == "no_evidence" and policy_count:
        severity = "unknown"
        _append_reason(reasons, "retention_never_run")
    else:
        severity = "unknown"
        _append_reason(reasons, "retention_unknown")

    if camera_count > 0 and policy_count <= 0:
        _append_reason(reasons, "retention_policy_risk")

    # Historical success is not evidence that CURRENT policies are healthy.
    if state.get("measurement_state") == "violating":
        if severity in {"ok", "unknown"}:
            severity = "warning"
        _append_reason(reasons, "retention_policy_risk")
    elif state.get("measurement_state") == "unknown":
        if severity == "ok":
            severity = "unknown"
        _append_reason(reasons, "retention_unknown")

    return {
        "status": str(last_status or ("running" if running else "unknown")),
        "severity": severity,
        "enabled": enabled if enabled is not None else None,
        "running": running,
        "last_status": last_status,
        "last_started_at": state.get("last_started_at"),
        "last_started_at_utc": state.get("last_started_at"),
        "last_started_at_system": _system_time(state.get("last_started_at"), ctx),
        "last_finished_at": state.get("last_finished_at"),
        "last_finished_at_utc": state.get("last_finished_at"),
        "last_finished_at_system": _system_time(state.get("last_finished_at"), ctx),
        "last_run_age_seconds": _retention_last_run_age_seconds(state, now),
        "policy_count": int(policy_count),
        "camera_count": int(camera_count),
        "deleted_segments_count": deleted_segments_count,
        "summary": {
            "run_count": int(state.get("run_count") or state.get("recent_count") or 0),
            "failed_count": int((state.get("last_summary") or {}).get("failed_count") or 0),
            "skipped_count": int((state.get("last_summary") or {}).get("skipped_count") or 0),
            "deleted_count": int((state.get("last_summary") or {}).get("deleted_count") or 0),
            "auto_free_space_run_count": int(free_space_state.get("run_count") or 0),
            "auto_free_space_deleted_count": int((free_space_state.get("last_summary") or {}).get("deleted_count") or 0),
            "auto_free_space_bytes_freed": int((free_space_state.get("last_summary") or {}).get("bytes_freed") or 0),
        },
        "auto_free_space_cleanup": free_space_state,
        "reason_codes": reasons,
        "evidence_status": "fresh" if running or normalized_status in {"success", "warning", "failed"} else "missing",
        "source": "durable_storage_operations",
    }


def _build_reconciliation_domain(storage_summary: dict[str, Any], ctx) -> dict[str, Any]:
    raw_reconciliation = storage_summary.get("reconciliation_summary")
    raw_cleanup = storage_summary.get("cleanup_candidates_summary")
    has_reconciliation_evidence = isinstance(raw_reconciliation, dict)
    has_cleanup_evidence = isinstance(raw_cleanup, dict)
    evidence_status = str((raw_reconciliation or {}).get("evidence_status") or "missing") if has_reconciliation_evidence else "missing"
    has_status_friendly_evidence = has_reconciliation_evidence and evidence_status in {"fresh", "completed"}
    reconciliation = raw_reconciliation if has_reconciliation_evidence else {}
    cleanup = raw_cleanup if has_cleanup_evidence else {}
    missing = int(reconciliation.get("missing_file_count") or 0)
    root_unavailable = int(reconciliation.get("root_unavailable_count") or 0)
    root_unresolved = int(reconciliation.get("root_unresolved_count") or 0)
    orphan = int(reconciliation.get("orphan_file_count") or 0)
    path_outside = int(reconciliation.get("path_outside_storage_count") or 0)
    invalid = int(reconciliation.get("invalid_path_count") or 0)
    category_counts = _as_dict(reconciliation.get("category_counts"))
    problem_count = max(int(reconciliation.get("problem_file_count") or 0),
                        sum(int(value or 0) for value in category_counts.values()),
                        missing + root_unavailable + root_unresolved + orphan + path_outside + invalid)
    cleanup_count = int(cleanup.get("count") or 0) if has_cleanup_evidence else 0
    scan_limited = bool(storage_summary.get("scan_limited"))
    partial = bool(storage_summary.get("partial"))
    reasons: list[str] = []

    has_known_problems = problem_count > 0
    if has_known_problems:
        severity = "error" if path_outside else "warning"
        _append_reason(reasons, "reconciliation_problems_found")
    elif not has_status_friendly_evidence:
        severity = "unknown"
        _append_reason(reasons, "no_evidence")
        _append_reason(reasons, "reconciliation_unknown")
    elif cleanup_count:
        severity = "warning"
        _append_reason(reasons, "cleanup_candidates_present")
    elif partial or scan_limited:
        severity = "warning"
        _append_reason(reasons, "reconciliation_unknown")
    else:
        severity = "ok"

    return {
        "status": "problems_found" if has_known_problems else "no_evidence" if not has_status_friendly_evidence else ("problems_found" if reasons else "ok"),
        "severity": severity,
        "missing_file_count": missing,
        "root_unavailable_count": root_unavailable,
        "root_unresolved_count": root_unresolved,
        "orphan_file_count": orphan,
        "path_outside_storage_count": path_outside,
        "problem_file_count": problem_count,
        "category_counts": category_counts,
        "scan_id": reconciliation.get("scan_id"),
        "reviewed_count": int(reconciliation.get("reviewed_count") or 0),
        "cleanup_candidate_count": cleanup_count,
        "scan_limited": scan_limited,
        "partial": partial,
        "reason_codes": reasons,
        "evidence_status": evidence_status,
        "source": reconciliation.get("source") or "reconciliation_evidence_missing",
        "last_checked_at": reconciliation.get("last_checked_at"),
        "last_checked_at_utc": reconciliation.get("last_checked_at"),
        "last_checked_at_system": _system_time(reconciliation.get("last_checked_at"), ctx),
    }


def _health_rollup_severity(domain_name: str, domain: dict[str, Any]) -> str:
    """An unrequested optional check is not missing operational-service evidence."""
    severity = domain.get("severity", "unknown")
    if domain_name == "live" and not domain.get("items") and severity in {"ok", "unknown"}:
        return "ok"
    reasons = set(domain.get("reason_codes") or [])
    if (
        domain_name == "reconciliation" and severity == "unknown"
        and domain.get("status") == "no_evidence" and "no_evidence" in reasons
        and reasons <= {"no_evidence", "reconciliation_unknown"}
        and not domain.get("problem_file_count") and not domain.get("cleanup_candidate_count")
        and not domain.get("partial") and not domain.get("scan_limited")
    ):
        return "ok"
    return severity


def build_operator_runtime_status(db: Session, *, overview: bool = False) -> dict[str, Any]:
    now = _utc_now()
    ctx = timezone_context(db)
    cameras = db.query(Camera).filter(Camera.deleted_at.is_(None)).order_by(Camera.id.asc()).all()
    recorder_domain, _camera_states, recorder_states = _build_recorder_domain(db, now, ctx, overview=overview)
    live_domain, live_by_camera = _build_live_domain(cameras)
    cameras_domain = _build_camera_domain(db, now, ctx, cameras, recorder_states, live_by_camera, overview=overview)
    storage_summary = (build_lightweight_storage_monitoring_summary(db, include_usage=False)
                       if overview else build_lightweight_storage_monitoring_summary(db))
    archive_paths = {item["id"]: item.get("host_path") or item.get("root_path")
                     for item in storage_summary.get("archive_roots", [])}
    for item in cameras_domain.get("items", []):
        if route := item.get("archive_route"):
            route["source_path"] = archive_paths.get(route["primary_root_id"])
            route["target_path"] = archive_paths.get(route["actual_root_id"] or route["effective_root_id"])
    storage_suspended = bool(_as_dict(storage_summary.get("auto_free_space_policy")).get("recording_suspended_by_low_disk"))
    live_evidence = {}
    for item in live_domain["items"]:
        if evidence := item.get("link_evidence"):
            live_evidence.setdefault(item["camera_id"], set()).add(evidence)
    source_issues = build_source_issues(cameras, recorder_states, now, live_evidence=live_evidence, storage_suspended=storage_suspended,
                                       default_archive_root_id=current_default_id(db) if storage_suspended else None)
    cameras_domain["source_issues"] = source_issues
    if source_issues:
        cameras_domain["severity"] = _rollup([cameras_domain["severity"], "warning"])
    storage_domain = _build_storage_domain(storage_summary, ctx)
    retention_domain = _build_retention_domain(db, now, ctx, storage_summary, include_usage=not overview)
    reconciliation_domain = _build_reconciliation_domain(storage_summary, ctx)
    domain_severities = [
        cameras_domain["severity"],
        _health_rollup_severity("live", live_domain),
        recorder_domain["severity"],
        storage_domain["severity"],
        retention_domain["severity"],
        _health_rollup_severity("reconciliation", reconciliation_domain),
    ]
    severity = _rollup(domain_severities)
    problem_count = sum(
        domain["summary"].get("error_count", 0)
        for domain in (cameras_domain, live_domain)
    ) + sum(1 for domain in (recorder_domain, storage_domain, retention_domain, reconciliation_domain) if domain["severity"] == "error")
    warning_count = sum(
        domain["summary"].get("warning_count", 0)
        for domain in (cameras_domain, live_domain)
    ) + len(source_issues) + sum(1 for domain in (recorder_domain, storage_domain, retention_domain, reconciliation_domain) if domain["severity"] == "warning")
    unknown_count = sum(
        domain["summary"].get("unknown_count", 0)
        for domain in (cameras_domain, live_domain)
    ) + sum(1 for domain in (recorder_domain, storage_domain, retention_domain, reconciliation_domain) if domain["severity"] == "unknown")

    return {
        "generated_at": _iso(now),
        "generated_at_utc": _iso(now),
        "generated_at_system": format_system_iso(now, ctx),
        "timezone": timezone_metadata(ctx),
        "system_timezone": ctx.name,
        "status": severity,
        "severity": severity,
        "summary": {
            "headline": f"Camera/live/recorder status is {severity}",
            "problem_count": int(problem_count),
            "warning_count": int(warning_count),
            "unknown_count": int(unknown_count),
        },
        "reason_codes": sorted(
            {
                reason
                for domain in (cameras_domain, live_domain)
                for item in domain.get("items", [])
                for reason in item.get("reason_codes", [])
            }
            | set(recorder_domain.get("safe_reason_codes") or [])
            | set(storage_domain.get("reason_codes") or [])
            | set(retention_domain.get("reason_codes") or [])
            | set(reconciliation_domain.get("reason_codes") or [])
            | {"ai_analysis_failed" if issue["kind"] == "ai" else "camera_unreachable" if issue.get("cause") == "unreachable"
               else "camera_event_channel_failed" for issue in source_issues}
        ),
        "domains": {
            "cameras": cameras_domain,
            "live": live_domain,
            "recorder": recorder_domain,
            "storage": storage_domain,
            "retention": retention_domain,
            "reconciliation": reconciliation_domain,
        },
    }
