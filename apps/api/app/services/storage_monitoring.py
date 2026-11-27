from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
import os
import re
import shutil
import threading
import time

from sqlalchemy import BigInteger, and_, case, cast, func, or_
from sqlalchemy.orm import Session, object_session

from app.core.config import settings
from app.core.sanitization import redact_text
from app.models.camera import Camera
from app.models.recording import ArchiveRoot, RecordingSegment
from app.models.storage_operation import StorageOperation
from app.services.audit_log import create_event
from app.services.recording_storage import (
    KMVMS_RECORDINGS_NAMESPACE,
    ROOT_RESOLUTION_PROBLEMS,
    VIDEO_EXTENSIONS,
    archive_mount_offline,
    archive_root_for_segment,
    archive_root_physical_volume_id,
    archive_root_public_status,
    archive_root_runtime_access_state,
    archive_root_runtime_path,
    is_kmvms_namespace_relative,
    list_archive_roots,
    resolve_segment_file_path,
    root_usage,
    segment_archive_root_resolution,
)
from app.services.archive_migration import bounded_migration_summary
from app.services.storage_archive_facts import (
    COUNTABLE_ARCHIVE_SEGMENT_STATUSES, METADATA_PROBLEM_STATUSES, archive_metadata_facts, archive_problem_rows,
)
from app.services.storage_contract import storage_contract
from app.services.timezone_contract import format_system_iso, timezone_context
from app.services.storage_operations_foundation import database_now, operation_summaries, safe_reason_code

OWNERSHIP_KM_VMS = "KM VMS"
RECORDER_SOURCE = "recorder"
SEGMENT_STATUS_DELETED = "deleted"
SCAN_MODE_METADATA_ONLY = "metadata_only"
SCAN_MODE_NAMESPACE_BOUNDED = "namespace_bounded"
MAX_NAMESPACE_FILES = 1000
MAX_NAMESPACE_DIRS = 300
MAX_SCAN_SECONDS = 3.0
MAX_SAMPLE_ITEMS = 50
_STORAGE_AUDIT_LOCK = threading.Lock()
TECHNICAL_DELETED_CAMERA_RE = re.compile(r"__deleted_\d+_\d+$")
_LAST_STORAGE_AUDIT_STATE: dict[str, dict] = {}
USEFUL_HISTORY_DAYS = 30
USEFUL_HISTORY_DAILY_LIMIT = 60
USEFUL_HISTORY_ATTENTION_LIMIT = 20
USEFUL_HISTORY_OPERATION_TYPES = ("retention_auto_run", "retention_auto_free_space")


def _utc_now() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _storage_root_path() -> Path:
    return Path(settings.storage_root)


def _safe_realpath(path: Path) -> str | None:
    try:
        return str(path.resolve())
    except OSError:
        return None


def _safe_relative(target: Path, root: Path) -> tuple[str | None, str | None, Path | None]:
    try:
        resolved_root = root.resolve()
        resolved_target = (resolved_root / target).resolve() if not target.is_absolute() else target.resolve()
        resolved_target.relative_to(resolved_root)
        return resolved_target.relative_to(resolved_root).as_posix(), None, resolved_target
    except ValueError:
        return None, "path_outside_storage", None
    except OSError as exc:
        return None, redact_text(str(exc)) or "path_error", None


def _segment_relative(segment: RecordingSegment, root: Path) -> tuple[str | None, str | None, Path | None]:
    if segment.relative_path:
        return _safe_relative(Path(segment.relative_path), root)
    if not segment.file_path:
        return None, "invalid_path", None
    return _safe_relative(Path(segment.file_path), root)


def _path_checks(root: Path) -> dict:
    offline = archive_mount_offline(root)
    exists = not offline and root.exists()
    is_dir = root.is_dir() if exists else False
    readable = os.access(root, os.R_OK) if exists else False
    writable = os.access(root, os.W_OK) if exists else False
    executable = os.access(root, os.X_OK) if exists else False
    status = "available" if exists and is_dir else "unavailable"
    error = None
    if not exists:
        error = "storage_root_missing"
    elif not is_dir:
        error = "storage_root_not_directory"
    elif not readable:
        status = "degraded"
        error = "storage_root_not_readable"
    elif not writable:
        status = "degraded"
        error = "storage_root_not_writable"

    return {
        "path_exists": exists,
        "is_dir": is_dir,
        "readable": readable,
        "writable": writable,
        "executable": executable,
        "can_write_test_file": None,
        "can_delete_test_file": None,
        "can_create_folder": None,
        "write_probe_status": "not_run_read_only_status",
        "write_probe_policy": "normal_status_does_not_create_or_delete_probe_files",
        "write_probe_note": "Actual write/delete capability must be validated separately with bounded stage6_test artifacts.",
        "permission_error": error if error and "not_" in error else None,
        "last_error": error,
        "status": status,
        "storage_root_realpath": None if offline else _safe_realpath(root),
    }


def _storage_audit_state(summary: dict) -> dict:
    checks = summary.get("storage_path_checks") or {}
    return {
        "status": summary.get("status"),
        "available": bool(summary.get("available")),
        "readable": bool(checks.get("readable")),
        "writable": bool(checks.get("writable")),
        "reason": checks.get("last_error"),
        "storage_namespace": summary.get("storage_namespace"),
        "storage_root": summary.get("container_runtime_storage_root"),
    }


def _storage_transition_event(previous: dict | None, current: dict) -> tuple[str | None, str]:
    if previous is None:
        if current["status"] == "unavailable":
            return "storage.unavailable", "error"
        if not current["writable"]:
            return "storage.unwritable", "warning"
        return None, "info"
    if bool(previous.get("available")) != bool(current.get("available")):
        return ("storage.available", "info") if current["available"] else ("storage.unavailable", "error")
    if bool(previous.get("writable")) != bool(current.get("writable")):
        return ("storage.writable", "info") if current["writable"] else ("storage.unwritable", "warning")
    if previous.get("status") != current.get("status"):
        return "storage.status_transition", "warning" if current.get("status") == "degraded" else "info"
    return None, "info"


def _maybe_audit_storage_transition(db: Session, summary: dict, *, actor=None) -> None:
    current = _storage_audit_state(summary)
    state_key = str(current.get("storage_root") or "default")
    with _STORAGE_AUDIT_LOCK:
        previous = _LAST_STORAGE_AUDIT_STATE.get(state_key)
        if previous == current:
            return
        event_type, severity = _storage_transition_event(previous, current)
        _LAST_STORAGE_AUDIT_STATE[state_key] = dict(current)
    if not event_type:
        return
    metadata = {
        "previous_status": previous.get("status") if previous else None,
        "current_status": current.get("status"),
        "previous_writable": previous.get("writable") if previous else None,
        "current_writable": current.get("writable"),
        "readable": current.get("readable"),
        "writable": current.get("writable"),
        "available": current.get("available"),
        "reason": current.get("reason"),
        "storage_namespace": current.get("storage_namespace"),
        "storage_root": current.get("storage_root"),
        "checked_at": summary.get("checked_at"),
        "capacity": summary.get("capacity"),
    }
    create_event(
        db=db,
        actor=actor,
        category="storage",
        event_type=event_type,
        severity=severity,
        message_ru=f"Storage status transition: {metadata['previous_status']} -> {metadata['current_status']}",
        message_en=f"Storage status transition: {metadata['previous_status']} -> {metadata['current_status']}",
        target_type="storage",
        target_id=current.get("storage_namespace"),
        metadata=metadata,
    )


def reset_storage_audit_state() -> None:
    with _STORAGE_AUDIT_LOCK:
        _LAST_STORAGE_AUDIT_STATE.clear()


def _capacity(root: Path) -> tuple[dict, str | None]:
    try:
        usage = shutil.disk_usage(root)
        return (
            {
                "total_bytes": int(usage.total),
                "used_bytes": int(usage.used),
                "free_bytes": int(usage.free),
                "available_bytes": int(usage.free),
                "filesystem_probe_status": "ok",
            },
            None,
        )
    except OSError as exc:
        return (
            {
                "total_bytes": None,
                "used_bytes": None,
                "free_bytes": None,
                "available_bytes": None,
                "filesystem_probe_status": "error",
            },
            redact_text(str(exc)),
        )


def _capacity_percent(numerator: int | None, denominator: int | None) -> float | None:
    if denominator in {None, 0} or numerator is None:
        return None
    try:
        return round((int(numerator) / int(denominator)) * 100, 2)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _build_volume_groups(db: Session, root_rows: list, archive_roots: list[dict]) -> list[dict]:
    root_status_by_id = {str(item.get("id")): item for item in archive_roots if item.get("id") is not None}
    groups: dict[str, dict] = {}
    for root_row in root_rows:
        root_id = str(getattr(root_row, "id", "") or "")
        public = root_status_by_id.get(root_id) or {}
        volume_id = public.get("physical_volume_id") or archive_root_physical_volume_id(root_row)
        group = groups.setdefault(
            volume_id,
            {
                "physical_volume_id": volume_id,
                "display_label": str(volume_id).lstrip("/") or "Storage",
                "capacity": {
                    "total_bytes": None,
                    "used_bytes": None,
                    "free_bytes": None,
                    "available_bytes": None,
                    "usage_percent": None,
                    "filesystem_probe_status": "unknown",
                },
                "roots": [],
                "archive_size_bytes": 0,
                "playable_file_count": 0,
                "segments_count": 0,
                "missing_file_count": 0,
                "root_unavailable_count": 0,
                "problem_file_count": 0,
            },
        )
        if public.get("read_access_state") == "available" and group["capacity"]["filesystem_probe_status"] == "unknown":
            capacity, _error = _capacity(archive_root_runtime_path(root_row))
            capacity["usage_percent"] = _capacity_percent(capacity.get("used_bytes"), capacity.get("total_bytes"))
            group["capacity"] = capacity
        group["roots"].append(
            {
                "id": root_id,
                "label": public.get("label"),
                "is_active": bool(public.get("is_active")),
                "active_write_target": bool(public.get("active_write_target")),
                "access_state": public.get("access_state"),
                "problem_category": public.get("problem_category"),
                "size_bytes": int(public.get("size_bytes") or 0),
                "existing_file_count": int(public.get("existing_file_count") or 0),
                "segments_count": int(public.get("segments_count") or 0),
                "missing_file_count": int(public.get("missing_file_count") or 0),
                "inaccessible_file_count": int(public.get("inaccessible_file_count") or 0),
                "root_access_problem_count": int(public.get("root_access_problem_count") or 0),
                "problem_file_count": int(public.get("problem_file_count") or 0),
            }
        )
        group["archive_size_bytes"] += int(public.get("size_bytes") or 0)
        group["playable_file_count"] += int(public.get("segments_count") or 0)
        group["segments_count"] += int(public.get("segments_count") or 0)
        group["missing_file_count"] += int(public.get("missing_file_count") or 0)
        group["root_unavailable_count"] += int(public.get("root_access_problem_count") or 0)
        group["problem_file_count"] += int(public.get("problem_file_count") or 0)
    return sorted(groups.values(), key=lambda item: item["physical_volume_id"])


def _is_technical_deleted_camera_label(value: str | None) -> bool:
    return bool(value and TECHNICAL_DELETED_CAMERA_RE.search(str(value)))


def _safe_camera_usage_label(*values: str | None, fallback: str = "Удалённая камера") -> str:
    for value in values:
        text = str(value or "").strip()
        if text and not _is_technical_deleted_camera_label(text):
            return text
    return fallback


def _empty_camera_usage(camera: Camera | None = None) -> dict:
    return {
        "camera_id": camera.id if camera else None,
        "camera_name": _safe_camera_usage_label(camera.name) if camera else None,
        "recording_count": 0,
        "segment_count": 0,
        "existing_file_count": 0,
        "missing_file_count": 0,
        "problem_file_count": 0,
        "problem_counts": {},
        "size_bytes": 0,
        "newest_recording_at": None,
        "oldest_recording_at": None,
        "container_format_counts": {},
        "file_extension_counts": {},
        "status_counts": {},
        "integrity_status_counts": {},
        "reconciliation_status_counts": {},
    }


def _bump_counter_map(row: dict, field: str, value: str | None) -> None:
    key = value or "unknown"
    counts = dict(row.get(field) or {})
    counts[key] = int(counts.get(key) or 0) + 1
    row[field] = counts


def _update_range(row: dict, started_at: datetime | None) -> None:
    if not started_at:
        return
    value = started_at.isoformat()
    if row["oldest_recording_at"] is None or value < row["oldest_recording_at"]:
        row["oldest_recording_at"] = value
    if row["newest_recording_at"] is None or value > row["newest_recording_at"]:
        row["newest_recording_at"] = value


def _is_kmvms_owned(segment: RecordingSegment) -> bool:
    return segment.ownership == OWNERSHIP_KM_VMS and segment.source == RECORDER_SOURCE


def _is_countable_archive_segment(segment: RecordingSegment) -> bool:
    return (
        _is_kmvms_owned(segment)
        and segment.deleted_at is None
        and segment.status in COUNTABLE_ARCHIVE_SEGMENT_STATUSES
    )


def _safe_stat_segment(segment: RecordingSegment, root: Path) -> tuple[str | None, int | None, str | None, Path | None]:
    if segment_archive_root_resolution(segment) != "resolved":
        return segment.relative_path, None, "root_unresolved", None
    try:
        db = object_session(segment)
        if db is None:
            return segment.relative_path, None, "metadata_unavailable", None
        root_row = archive_root_for_segment(db, segment)
        if root_row is not None:
            access = archive_root_runtime_access_state(root_row)
            if access.get("read_access_state") != "available":
                return segment.relative_path, None, "root_unavailable", None
        target = resolve_segment_file_path(db, segment)
        rel_path = segment.relative_path
    except FileNotFoundError:
        return segment.relative_path, None, "missing_file", None
    except ValueError as exc:
        error = str(exc) or "invalid_path"
        if error in ROOT_RESOLUTION_PROBLEMS or error == "root_unresolved":
            return segment.relative_path, None, "root_unresolved", None
        if error == "path_outside_archive_root":
            return segment.relative_path, None, "path_outside_storage", None
        return segment.relative_path, None, "invalid_path", None
    except Exception:
        return segment.relative_path, None, "verification_error", None
    try:
        stat = target.stat()
        if not target.is_file():
            return rel_path, None, "not_file", target
        return rel_path, int(stat.st_size), None, target
    except FileNotFoundError:
        return rel_path, None, "missing_file", target
    except OSError:
        return rel_path, None, "verification_error", target


def _observe_namespace(root: Path, owned_paths: set[str]) -> dict:
    namespace_root = root / KMVMS_RECORDINGS_NAMESPACE
    observations = {
        "namespace_root": str(namespace_root),
        "namespace_exists": namespace_root.exists(),
        "scan_mode": SCAN_MODE_NAMESPACE_BOUNDED,
        "scan_limited": False,
        "partial": False,
        "partial_reason": None,
        "max_files": MAX_NAMESPACE_FILES,
        "max_dirs": MAX_NAMESPACE_DIRS,
        "max_seconds": MAX_SCAN_SECONDS,
        "scanned_files": 0,
        "scanned_dirs": 0,
        "orphan_file_count": 0,
        "foreign_unknown_count": 0,
        "samples": [],
        "errors": [],
    }
    if not namespace_root.exists() or not namespace_root.is_dir():
        return observations

    start = time.monotonic()
    try:
        for current_root, dirs, files in os.walk(namespace_root, followlinks=False):
            observations["scanned_dirs"] += 1
            if observations["scanned_dirs"] > MAX_NAMESPACE_DIRS:
                observations["scan_limited"] = True
                observations["partial"] = True
                observations["partial_reason"] = "max_dirs"
                break
            if time.monotonic() - start > MAX_SCAN_SECONDS:
                observations["scan_limited"] = True
                observations["partial"] = True
                observations["partial_reason"] = "max_seconds"
                break

            dirs[:] = [name for name in dirs if not (Path(current_root) / name).is_symlink()]
            for name in files:
                path = Path(current_root) / name
                if path.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                observations["scanned_files"] += 1
                if observations["scanned_files"] > MAX_NAMESPACE_FILES:
                    observations["scan_limited"] = True
                    observations["partial"] = True
                    observations["partial_reason"] = "max_files"
                    break
                rel_path, path_error, _target = _safe_relative(path, root)
                if path_error or not rel_path:
                    observations["foreign_unknown_count"] += 1
                    continue
                if rel_path in owned_paths:
                    continue
                observations["orphan_file_count"] += 1
                if len(observations["samples"]) < MAX_SAMPLE_ITEMS:
                    observations["samples"].append(
                        {
                            "relative_path": rel_path,
                            "observation": "file_in_kmvms_namespace_without_owned_metadata",
                        }
                    )
            if observations["scan_limited"]:
                break
    except OSError as exc:
        observations["errors"].append(redact_text(str(exc)))
        observations["partial"] = True
        observations["partial_reason"] = "scan_error"
    return observations


def _safe_last_summary(value: dict | None) -> dict:
    value = value or {}
    return {
        "ok": value.get("ok"),
        "status": value.get("status"),
        "operation": value.get("operation"),
        "requested_count": int(value.get("requested_count") or 0),
        "planned_count": int(value.get("planned_count") or 0),
        "deleted_count": int(value.get("deleted_count") or 0),
        "skipped_count": int(value.get("skipped_count") or 0),
        "failed_count": int(value.get("failed_count") or 0),
        "bytes_freed": int(value.get("bytes_freed") or 0),
        "age_due_count": int(value.get("age_due_count") or 0),
        "quota_overage_bytes": int(value.get("quota_overage_bytes") or 0),
        "unknown_size_count": int(value.get("unknown_size_count") or 0),
        "measurement_confidence": value.get("measurement_confidence"),
        "initial_free_percent": value.get("initial_free_percent"),
        "final_free_percent": value.get("final_free_percent"),
        "target_percent": value.get("target_percent"),
        "reason_counts": dict(value.get("reason_counts") or {}),
        "item_reason_counts": dict(value.get("item_reason_counts") or {}),
        "skipped_reason_counts": dict(value.get("skipped_reason_counts") or {}),
        "failed_reason_counts": dict(value.get("failed_reason_counts") or {}),
        "observability": dict(value.get("observability") or {}),
        "warnings": list(value.get("warnings") or [])[:MAX_SAMPLE_ITEMS],
    }


def _safe_camera_usage(rows: list[dict] | None) -> list[dict]:
    safe_rows = []
    for row in rows or []:
        safe_rows.append(
            {
                "camera_id": row.get("camera_id"),
                "camera_name": row.get("camera_name"),
                "camera_deleted": bool(row.get("camera_deleted")),
                "recording_count": int(row.get("recording_count") or 0),
                "segment_count": int(row.get("segment_count") or 0),
                "existing_file_count": int(row.get("existing_file_count") or 0),
                "missing_file_count": int(row.get("missing_file_count") or 0),
                "problem_file_count": int(row.get("problem_file_count") or 0),
                "problem_counts": {
                    str(reason): int(count or 0)
                    for reason, count in (row.get("problem_counts") or {}).items()
                    if str(reason) in {
                        "missing_file",
                        "root_unavailable",
                        "root_unresolved",
                        "path_outside_storage",
                        "invalid_path",
                        "not_file",
                        "metadata_unavailable",
                        "verification_error",
                    }
                    and int(count or 0) > 0
                },
                "size_bytes": int(row.get("size_bytes") or 0),
                "oldest_recording_at": row.get("oldest_recording_at"),
                "newest_recording_at": row.get("newest_recording_at"),
                "status_counts": dict(row.get("status_counts") or {}),
                "integrity_status_counts": dict(row.get("integrity_status_counts") or {}),
                "reconciliation_status_counts": dict(row.get("reconciliation_status_counts") or {}),
                "evidence_status": row.get("evidence_status") or "unknown",
            }
        )
    return safe_rows


def _storage_problem_details(reconciliation: dict, namespace_observations: dict) -> dict:
    labels = {
        "missing_file": "файл отсутствует",
        "root_unavailable": "корень архива недоступен",
        "active_root_not_writable": "активный корень архива недоступен для записи",
        "root_unresolved": "не определено расположение записи",
        "orphan_file": "файл без записи в базе",
        "invalid_path": "некорректный путь",
        "path_outside_storage": "путь вне хранилища",
    }
    labels_en = {
        "missing_file": "recording file is missing",
        "root_unavailable": "archive root is unavailable",
        "active_root_not_writable": "active archive root is not writable",
        "root_unresolved": "recording location is unresolved",
        "orphan_file": "file has no metadata row",
        "invalid_path": "invalid path",
        "path_outside_storage": "path is outside storage",
    }
    labels_zh_cn = {
        "missing_file": "录像文件缺失",
        "root_unavailable": "归档根目录不可用",
        "active_root_not_writable": "活动归档根目录不可写",
        "root_unresolved": "无法确定录像位置",
        "orphan_file": "文件没有元数据记录",
        "invalid_path": "路径无效",
        "path_outside_storage": "路径位于存储之外",
    }
    reasons = {
        "missing_file": "Строка метаданных ссылается на файл, который не виден на диске. Удаление метаданных этим экраном не выполняется.",
        "root_unavailable": "Расположение архива сейчас недоступно для чтения. Записи из него нельзя считать отсутствующими файлами, пока сам корень не доступен.",
        "active_root_not_writable": "Активное расположение доступно для чтения, но запись в него не подтверждена. Проверьте права доступа к папке архива.",
        "root_unresolved": "Для записи нельзя однозначно подтвердить корень архива. Воспроизведение и удаление заблокированы до безопасного разрешения.",
        "orphan_file": "Файл не имеет доверенной строки метаданных KM VMS, поэтому его нельзя удалить или присвоить автоматически.",
        "invalid_path": "Путь в метаданных некорректен и требует ручной проверки.",
        "path_outside_storage": "Путь выходит за границы настроенного хранилища и не может исправляться автоматически.",
    }
    reasons_en = {
        "missing_file": "Metadata points to a file that is not visible on disk. This status screen does not delete metadata.",
        "root_unavailable": "The archive location cannot currently be read. Its recordings cannot be classified as missing until the root is available.",
        "active_root_not_writable": "The active location is readable, but write access is not confirmed. Check access rights for the archive folder.",
        "root_unresolved": "The recording's archive root cannot be proven unambiguously. Playback and deletion stay blocked until it is resolved safely.",
        "orphan_file": "The file has no trusted KM VMS metadata row, so it cannot be deleted or adopted automatically.",
        "invalid_path": "The metadata path is invalid and requires manual review.",
        "path_outside_storage": "The path leaves the configured storage boundary and cannot be fixed automatically.",
    }
    reasons_zh_cn = {
        "missing_file": "元数据指向磁盘上不可见的文件。此状态页面不会删除元数据。",
        "root_unavailable": "当前无法读取归档位置。在根目录恢复可用之前，不能将其中的录像判定为文件缺失。",
        "active_root_not_writable": "活动位置可读，但尚未确认写入权限。请检查归档文件夹的访问权限。",
        "root_unresolved": "无法唯一确认录像所属的归档根目录。在安全解决之前，播放和删除保持阻止状态。",
        "orphan_file": "该文件没有可信的 KM VMS 元数据记录，因此不能自动删除或接管。",
        "invalid_path": "元数据路径无效，需要手动检查。",
        "path_outside_storage": "路径超出已配置的存储边界，无法自动修复。",
    }
    category_counts = {
        "missing_file": int(reconciliation.get("missing_file_count") or 0),
        "root_unavailable": int(reconciliation.get("root_unavailable_count") or 0),
        "active_root_not_writable": int(reconciliation.get("active_root_write_problem_count") or 0),
        "root_unresolved": int(reconciliation.get("root_unresolved_count") or 0),
        "orphan_file": int(reconciliation.get("orphan_file_count") or 0),
        "invalid_path": int(reconciliation.get("invalid_path_count") or 0),
        "path_outside_storage": int(reconciliation.get("path_outside_storage_count") or 0),
    }
    category_counts = {key: value for key, value in category_counts.items() if value > 0}
    samples = []
    for item in namespace_observations.get("samples") or []:
        if len(samples) >= MAX_SAMPLE_ITEMS:
            break
        relative_path = str(item.get("relative_path") or "")
        samples.append(
            {
                "category": "orphan_file",
                "sample_name": Path(relative_path).name if relative_path else None,
                "relative_path_redacted": bool(relative_path),
                "archive_root_id": item.get("archive_root_id"),
            }
        )
    return {
        "total_problem_count": int(sum(category_counts.values())),
        "category_counts": category_counts,
        "categories": [
            {
                "code": code,
                "label_ru": labels.get(code, code),
                "label_en": labels_en.get(code, code),
                "label_zh_cn": labels_zh_cn.get(code, code),
                "count": count,
                "safe_action_status": "manual_review_required",
                "reason_no_action_available": reasons.get(code, "Нет безопасного автоматического действия для этой категории."),
                "reason_no_action_available_en": reasons_en.get(code, "No safe automatic action is available for this category."),
                "reason_no_action_available_zh_cn": reasons_zh_cn.get(code, "此类别没有可用的安全自动操作。"),
            }
            for code, count in sorted(category_counts.items(), key=lambda item: (-item[1], item[0]))
        ],
        "samples": samples,
        "safe_action_contract": "Status summary is read-only: no file deletion, import, adoption, or automatic metadata mutation.",
        "raw_absolute_paths_included": False,
    }


def _build_storage_operations_summary(db: Session, summary: dict, *, archive_facts=None) -> dict:
    from app.services.retention_automation import auto_free_runtime_status, retention_runtime_status

    capacity = summary.get("capacity") or {}
    total = capacity.get("total_bytes")
    used = capacity.get("used_bytes")
    free = capacity.get("free_bytes")
    policy = summary.get("auto_free_space_policy") or {}
    retention = retention_runtime_status(db, archive_facts=archive_facts)
    auto_cleanup = auto_free_runtime_status(db, policy=policy)
    reconciliation = summary.get("reconciliation_summary") or {}
    reconciliation_categories = dict(reconciliation.get("category_counts") or {})
    cleanup = summary.get("cleanup_candidates_summary") or {}
    namespace = summary.get("namespace_observations") or {}
    durable_operations = summary.get("operation_summaries") or {
        "available": False,
        "active": [],
        "interrupted": [],
        "recent": [],
    }
    owned = summary.get("owned_archive") or {}
    path_checks = summary.get("storage_path_checks") or {}
    archive_roots = summary.get("archive_roots") or []
    volume_groups = summary.get("volume_groups") or []
    operation_archive_roots = [
        {key: value for key, value in root.items() if key not in {"configured_path", "root_path", "path", "archive_host_path"}}
        for root in archive_roots
    ]
    active_root = next((root for root in operation_archive_roots if root.get("is_active")), None)
    path_available = active_root.get("is_available") if active_root is not None else summary.get("available")
    path_readable = active_root.get("is_readable") if active_root is not None else path_checks.get("readable")
    path_writable = active_root.get("is_writable") if active_root is not None else path_checks.get("writable")

    retention_last = _safe_last_summary(retention.get("last_summary"))
    auto_last = _safe_last_summary(auto_cleanup.get("last_summary"))

    return {
        "checked_at": summary.get("checked_at"),
        "status": summary.get("status") or "unknown",
        "capacity": {
            "total_bytes": total,
            "used_bytes": used,
            "free_bytes": free,
            "available_bytes": capacity.get("available_bytes"),
            "usage_percent": _capacity_percent(used, total),
            "free_percent": _capacity_percent(free, total),
            "filesystem_probe_status": capacity.get("filesystem_probe_status"),
        },
        "path_health": {
            "available": path_available if isinstance(path_available, bool) else None,
            "readable": path_readable if isinstance(path_readable, bool) else None,
            "writable": path_writable if isinstance(path_writable, bool) else None,
            "filesystem_probe_status": capacity.get("filesystem_probe_status"),
            "status": path_checks.get("status"),
            "reason": (active_root or {}).get("problem") or path_checks.get("last_error"),
        },
        "archive_roots": operation_archive_roots,
        "volume_groups": volume_groups,
        "active_archive_root": active_root,
        "namespace_health": {
            "storage_namespace": summary.get("storage_namespace"),
            "namespace_exists": None,
            "namespace_status": "unknown",
            "evidence_status": "not_checked",
            "scan_mode": summary.get("scan_mode"),
            "scan_limited": bool(summary.get("scan_limited")),
            "partial": bool(summary.get("partial")),
            "partial_reason": summary.get("partial_reason"),
            "scanned_files": None,
            "scanned_dirs": None,
        },
        "owned_archive": {
            "size_bytes": int(owned.get("kmvms_owned_archive_size_bytes") or owned.get("kmvms_owned_archive_bytes") or 0),
            "segments_count": int(owned.get("kmvms_owned_segments_count") or 0),
            "existing_file_count": (
                int(owned.get("kmvms_owned_existing_file_count"))
                if owned.get("kmvms_owned_existing_file_count") is not None
                else None
            ),
            "missing_file_count": int(owned.get("kmvms_owned_missing_file_count") or 0),
            "root_unavailable_count": int(owned.get("kmvms_owned_root_unavailable_count") or 0),
            "active_root_write_problem_count": int(owned.get("kmvms_active_root_write_problem_count") or 0),
            "problem_file_count": int(owned.get("kmvms_owned_problem_file_count") or 0),
            "skipped_foreign_metadata_rows": int(owned.get("skipped_foreign_metadata_rows") or 0),
            "deleted_metadata_rows_excluded": int(owned.get("deleted_metadata_rows_excluded") or 0),
            "evidence_status": owned.get("evidence_status") or "unknown",
        },
        "per_camera_usage": _safe_camera_usage(summary.get("camera_usage")),
        "low_disk_policy": {
            "state": policy.get("state") or "unknown",
            "policy_state": policy.get("policy_state") or "OFF",
            "auto_free_space_cleanup_enabled": bool(policy.get("auto_free_space_cleanup_enabled")),
            "auto_free_space_cleanup_effective": bool(policy.get("auto_free_space_cleanup_effective")),
            "acknowledgement_required": bool(policy.get("acknowledgement_required")),
            "terms_version": policy.get("terms_version"),
            "warning_threshold_percent": policy.get("warning_threshold_percent"),
            "cleanup_threshold_percent": policy.get("cleanup_threshold_percent"),
            "recovery_threshold_percent": policy.get("recovery_threshold_percent"),
            "critical_threshold_percent": policy.get("critical_threshold_percent"),
            "cleanup_allowed": bool(policy.get("cleanup_allowed")),
            "critical_recording_suspend_required": bool(policy.get("critical_recording_suspend_required")),
            "recording_suspended_by_low_disk": bool(policy.get("recording_suspended_by_low_disk")),
            "free_percent": policy.get("free_percent"),
            "free_bytes": policy.get("free_bytes"),
            "volume_groups": list(policy.get("volume_groups") or [])[:32],
        },
        "auto_free_space_cleanup": {
            "enabled": bool(auto_cleanup.get("enabled")),
            "effective_enabled": bool(auto_cleanup.get("effective_enabled")),
            "acknowledgement_required": bool(auto_cleanup.get("acknowledgement_required")),
            "terms_version": auto_cleanup.get("terms_version"),
            "running": bool(auto_cleanup.get("running")),
            "last_started_at": auto_cleanup.get("last_started_at"),
            "last_finished_at": auto_cleanup.get("last_finished_at"),
            "last_status": auto_cleanup.get("last_status") or "never_run",
            "last_trigger": auto_cleanup.get("last_trigger"),
            "last_error": redact_text(str(auto_cleanup.get("last_error") or "")) or None,
            "run_count": int(auto_cleanup.get("run_count") or 0),
            "last_summary": auto_last,
            "volume_groups": list(auto_cleanup.get("volume_groups") or [])[:32],
        },
        "retention": {
            "enabled": retention.get("enabled"),
            "state": retention.get("state"),
            "measurement_state": retention.get("measurement_state"),
            "measurement_at": retention.get("measurement_at"),
            "violating_camera_count": int(retention.get("violating_camera_count") or 0),
            "unknown_camera_count": int(retention.get("unknown_camera_count") or 0),
            "quota_overage_bytes": int(retention.get("quota_overage_bytes") or 0),
            "problem_camera_count": int(retention.get("problem_camera_count") or 0),
            "problem_cameras": list(retention.get("problem_cameras") or [])[:20],
            "problem_cameras_truncated": bool(retention.get("problem_cameras_truncated")),
            "running": bool(retention.get("running")),
            "pending": bool(retention.get("pending")),
            "pending_new_policy": bool(retention.get("pending_new_policy")),
            "configured_camera_count": int(retention.get("configured_camera_count") or 0),
            "active_camera_count": int(retention.get("active_camera_count") or 0),
            "disabled_camera_count": int(retention.get("disabled_camera_count") or 0),
            "retained_deleted_camera_count": int(retention.get("retained_deleted_camera_count") or 0),
            "meaningful_rule_camera_count": int(retention.get("meaningful_rule_camera_count") or 0),
            "missing_or_invalid_rule_camera_count": int(retention.get("missing_or_invalid_rule_camera_count") or 0),
            "next_due_at": retention.get("next_due_at"),
            "last_started_at": retention.get("last_started_at"),
            "last_finished_at": retention.get("last_finished_at"),
            "last_status": retention.get("last_status") or "never_run",
            "last_error": redact_text(str(retention.get("last_error") or "")) or None,
            "run_count": int(retention.get("run_count") or retention.get("recent_count") or 0),
            "last_summary": retention_last,
        },
        "reconciliation": {
            "status": reconciliation.get("status") or "not_run",
            "evidence_status": reconciliation.get("evidence_status") or "missing",
            "source": reconciliation.get("source"),
            "scan_id": reconciliation.get("scan_id"),
            "active": bool(reconciliation.get("active")),
            "phase": reconciliation.get("phase"),
            "checked_count": int(reconciliation.get("checked_count") or 0),
            "failed_count": int(reconciliation.get("failed_count") or 0),
            "category_counts": reconciliation_categories,
            "missing_file_count": int(reconciliation.get("missing_file_count") or 0),
            "root_unavailable_count": int(reconciliation.get("root_unavailable_count") or 0),
            "active_root_write_problem_count": int(reconciliation.get("active_root_write_problem_count") or 0),
            "root_unresolved_count": int(reconciliation.get("root_unresolved_count") or 0),
            "orphan_file_count": (
                int(reconciliation.get("orphan_file_count"))
                if reconciliation.get("orphan_file_count") is not None
                else None
            ),
            "invalid_path_count": int(reconciliation.get("invalid_path_count") or 0),
            "path_outside_storage_count": int(reconciliation.get("path_outside_storage_count") or 0),
            "foreign_unknown_count": int(reconciliation.get("foreign_unknown_count") or 0),
            "problem_file_count": int(
                reconciliation.get("problem_file_count")
                if reconciliation.get("problem_file_count") is not None
                else sum(reconciliation_categories.values())
            ),
            "cleanup_candidate_count": int(cleanup.get("count") or 0),
            "cleanup_review_only": True,
            "problem_details": reconciliation.get("problem_details") or {},
            "scan_limited": bool(summary.get("scan_limited")),
            "partial": reconciliation.get("status") == "partial" or bool(summary.get("partial")),
            "last_checked_at": reconciliation.get("last_checked_at"),
        },
        "recent_operations": {
            "available": bool(durable_operations.get("available")),
            "items": list(durable_operations.get("recent") or [])[:20],
        },
        "active_operations": list(durable_operations.get("active") or [])[:8],
        "interrupted_operations": list(durable_operations.get("interrupted") or [])[:8],
    }


def _history_source(operation_type: str) -> str:
    return "camera_retention" if operation_type == "retention_auto_run" else "auto_free_space"


def useful_storage_operation_history(db: Session, *, period_days=30, operation_type=None, result_status=None, limit=20, offset=0) -> dict:
    """Return bounded, display-safe history only when the operator opens it."""
    from app.services.archive_operation_history import archive_operation_history_items
    # StorageOperation timestamps are DB-wall-clock values from database_now,
    # not UTC-naive recording timestamps. Read them using their own clock.
    now = database_now(db)
    since_24h = now - timedelta(hours=24)
    since_history = now - timedelta(days=USEFUL_HISTORY_DAYS)
    # PostgreSQL JSON.as_integer() emits INT4, which overflows above 2 GiB.
    # Count and byte totals are storage quantities, not 32-bit UI counters.
    deleted_expr = func.coalesce(cast(StorageOperation.result["deleted_count"].as_string(), BigInteger), 0)
    bytes_expr = func.coalesce(cast(StorageOperation.result["bytes_freed"].as_string(), BigInteger), 0)

    aggregate_rows = (
        db.query(
            StorageOperation.operation_type,
            func.count(StorageOperation.id),
            func.coalesce(func.sum(deleted_expr), 0),
            func.coalesce(func.sum(bytes_expr), 0),
            func.sum(case((StorageOperation.status.in_(("failed", "blocked", "partial", "interrupted")), 1), else_=0)),
        )
        .filter(
            StorageOperation.operation_type.in_(USEFUL_HISTORY_OPERATION_TYPES),
            StorageOperation.finished_at.isnot(None),
            StorageOperation.finished_at >= since_24h,
        )
        .group_by(StorageOperation.operation_type)
        .all()
    )
    aggregates = {
        str(row[0]): {
            "run_count": int(row[1] or 0),
            "deleted_count": int(row[2] or 0),
            "bytes_freed": int(row[3] or 0),
            "failed_runs": int(row[4] or 0),
        }
        for row in aggregate_rows
    }

    daily_rows = (
        db.query(
            func.date(StorageOperation.finished_at).label("day"),
            StorageOperation.operation_type,
            func.coalesce(func.sum(deleted_expr), 0),
            func.coalesce(func.sum(bytes_expr), 0),
        )
        .filter(
            StorageOperation.operation_type.in_(USEFUL_HISTORY_OPERATION_TYPES),
            StorageOperation.finished_at.isnot(None),
            StorageOperation.finished_at >= since_history,
            or_(deleted_expr > 0, bytes_expr > 0),
        )
        .group_by(func.date(StorageOperation.finished_at), StorageOperation.operation_type)
        .order_by(func.date(StorageOperation.finished_at).desc(), StorageOperation.operation_type.asc())
        .limit(USEFUL_HISTORY_DAILY_LIMIT)
        .all()
    )

    history = archive_operation_history_items(db, period_days=period_days, operation_type=operation_type,
                                             result_status=result_status, limit=limit, offset=offset)

    summary: dict[str, dict] = {}
    for operation_type in USEFUL_HISTORY_OPERATION_TYPES:
        facts = aggregates.get(operation_type, {"run_count": 0, "deleted_count": 0, "bytes_freed": 0})
        summary[_history_source(operation_type)] = {
            **facts,
            "state": (
                "not_run" if not facts["run_count"] else "needs_attention" if facts.get("failed_runs") else "deleted"
                if facts["deleted_count"] > 0 or facts["bytes_freed"] > 0
                else "no_deletion_required"
                if operation_type == "retention_auto_run"
                else "not_triggered"
            ),
        }

    return {
        "available": True,
        "generated_at": _utc_now(),
        "window_hours": 24,
        "summary": summary,
        "daily_items": [
            {
                "day": str(row[0]),
                "source": _history_source(str(row[1])),
                "deleted_count": int(row[2] or 0),
                "bytes_freed": int(row[3] or 0),
            }
            for row in daily_rows
        ],
        **history,
    }


def build_storage_monitoring_summary(
    db: Session,
    *,
    include_namespace_observations: bool = True,
    write_audit: bool = False,
    audit_actor=None,
) -> dict:
    root = _storage_root_path()
    archive_root_rows = list_archive_roots(db)
    checked_at = _utc_now()
    warnings: list[str] = []
    errors: list[str] = []

    path_checks = _path_checks(root)
    capacity, capacity_error = _capacity(root) if path_checks["path_exists"] and path_checks["is_dir"] else (
        {
            "total_bytes": None,
            "used_bytes": None,
            "free_bytes": None,
            "available_bytes": None,
            "filesystem_probe_status": "storage_unavailable",
        },
        path_checks.get("last_error"),
    )
    if capacity_error:
        errors.append(capacity_error)

    cameras = {camera.id: camera for camera in db.query(Camera).order_by(Camera.id.asc()).all()}
    camera_usage: dict[int, dict] = {
        camera_id: _empty_camera_usage(camera)
        for camera_id, camera in cameras.items()
        if camera.deleted_at is None
    }
    status_counts = Counter()
    integrity_counts = Counter()
    reconciliation_counts = Counter()
    container_counts = Counter()
    extension_counts = Counter()
    owned_paths_by_root: dict[str, set[str]] = defaultdict(set)
    invalid_path_count = 0
    path_outside_count = 0
    owned_existing_count = 0
    owned_missing_count = 0
    owned_root_unavailable_count = 0
    owned_root_unresolved_count = 0
    owned_problem_count = 0
    owned_archive_size = 0
    skipped_foreign_metadata = 0
    deleted_metadata_rows = 0
    archive_roots = []
    for root_row in archive_root_rows:
        root_status = archive_root_public_status(root_row, include_path=True)
        root_status.update(root_usage(db, root_row))
        archive_roots.append(root_status)
    root_access_problem_count = sum(int(root.get("root_access_problem_count") or 0) for root in archive_roots)
    active_root_write_problem_count = sum(
        1
        for root in archive_roots
        if root.get("is_active") and root.get("write_access_state") != "available"
    )

    segments = db.query(RecordingSegment).order_by(RecordingSegment.id.asc()).all()
    for segment in segments:
        if not _is_kmvms_owned(segment):
            skipped_foreign_metadata += 1
            continue
        if segment.status == SEGMENT_STATUS_DELETED:
            deleted_metadata_rows += 1
            continue
        if (
            segment.archive_root_id
            and segment_archive_root_resolution(segment) == "resolved"
            and is_kmvms_namespace_relative(segment.relative_path)
        ):
            owned_paths_by_root[str(segment.archive_root_id)].add(
                str(segment.relative_path).replace("\\", "/").lstrip("/")
            )
        if not _is_countable_archive_segment(segment):
            status_counts[segment.status or "unknown"] += 1
            integrity_counts[segment.integrity_status or "unknown"] += 1
            reconciliation_counts[segment.reconciliation_status or "unknown"] += 1
            container_counts[segment.container_format or "unknown"] += 1
            extension_counts[segment.file_extension or "unknown"] += 1
            continue

        row = camera_usage.setdefault(segment.camera_id, _empty_camera_usage(cameras.get(segment.camera_id)))
        if row["camera_id"] is None:
            row["camera_id"] = segment.camera_id
        camera = cameras.get(segment.camera_id)
        if camera and camera.deleted_at is not None:
            row["camera_name"] = _safe_camera_usage_label(
                segment.camera_name_snapshot,
                camera.name,
            )
        elif not row.get("camera_name") or _is_technical_deleted_camera_label(row.get("camera_name")):
            row["camera_name"] = _safe_camera_usage_label(
                segment.camera_name_snapshot,
                camera.name if camera else None,
            )
        row["recording_count"] += 1
        row["segment_count"] += 1
        _update_range(row, segment.started_at)
        _bump_counter_map(row, "status_counts", segment.status)
        _bump_counter_map(row, "integrity_status_counts", segment.integrity_status)
        _bump_counter_map(row, "container_format_counts", segment.container_format)
        _bump_counter_map(row, "file_extension_counts", segment.file_extension)
        status_counts[segment.status or "unknown"] += 1
        integrity_counts[segment.integrity_status or "unknown"] += 1
        reconciliation_counts[segment.reconciliation_status or "unknown"] += 1
        container_counts[segment.container_format or "unknown"] += 1
        extension_counts[segment.file_extension or "unknown"] += 1

        rel_path, size, problem, _target = _safe_stat_segment(segment, root)
        if problem is None and size is not None:
            owned_existing_count += 1
            row["existing_file_count"] += 1
            row["size_bytes"] += size
            owned_archive_size += size
        else:
            owned_problem_count += 1
            row["problem_file_count"] += 1
            if problem:
                _bump_counter_map(row, "problem_counts", problem)
            if problem == "missing_file":
                owned_missing_count += 1
                row["missing_file_count"] += 1
            elif problem == "root_unavailable":
                owned_root_unavailable_count += 1
            elif problem == "root_unresolved":
                owned_root_unresolved_count += 1
            elif problem == "path_outside_storage":
                path_outside_count += 1
            elif problem == "invalid_path":
                invalid_path_count += 1
            if problem:
                warnings.append(f"segment_{segment.id}:{problem}")

    namespace_observations = {
        "scan_mode": SCAN_MODE_METADATA_ONLY,
        "scan_limited": False,
        "partial": False,
        "partial_reason": None,
        "orphan_file_count": 0,
        "foreign_unknown_count": 0,
        "samples": [],
        "errors": [],
        "roots": [],
    }
    if include_namespace_observations:
        namespace_observations["scan_mode"] = SCAN_MODE_NAMESPACE_BOUNDED
        for root_row in archive_root_rows:
            root_id = str(getattr(root_row, "id", "") or "")
            access = archive_root_runtime_access_state(root_row)
            if access.get("read_access_state") != "available":
                namespace_observations["roots"].append(
                    {
                        "root_id": root_id,
                        "status": "skipped_unavailable",
                        "orphan_file_count": 0,
                        "partial": False,
                    }
                )
                continue
            observed = _observe_namespace(
                archive_root_runtime_path(root_row),
                owned_paths_by_root.get(root_id, set()),
            )
            namespace_observations["scanned_files"] = int(namespace_observations.get("scanned_files") or 0) + int(observed.get("scanned_files") or 0)
            namespace_observations["scanned_dirs"] = int(namespace_observations.get("scanned_dirs") or 0) + int(observed.get("scanned_dirs") or 0)
            namespace_observations["orphan_file_count"] += int(observed.get("orphan_file_count") or 0)
            namespace_observations["foreign_unknown_count"] += int(observed.get("foreign_unknown_count") or 0)
            namespace_observations["scan_limited"] = bool(namespace_observations["scan_limited"] or observed.get("scan_limited"))
            namespace_observations["partial"] = bool(namespace_observations["partial"] or observed.get("partial"))
            if not namespace_observations.get("partial_reason") and observed.get("partial_reason"):
                namespace_observations["partial_reason"] = observed.get("partial_reason")
            namespace_observations["errors"].extend((observed.get("errors") or [])[:MAX_SAMPLE_ITEMS])
            remaining_samples = max(0, MAX_SAMPLE_ITEMS - len(namespace_observations["samples"]))
            namespace_observations["samples"].extend(
                {**sample, "root_id": root_id}
                for sample in (observed.get("samples") or [])[:remaining_samples]
            )
            namespace_observations["roots"].append(
                {
                    "root_id": root_id,
                    "status": "partial" if observed.get("partial") else "completed",
                    "orphan_file_count": int(observed.get("orphan_file_count") or 0),
                    "partial": bool(observed.get("partial")),
                }
            )
        errors.extend(namespace_observations.get("errors") or [])

    scan_limited = bool(namespace_observations.get("scan_limited"))
    partial = bool(namespace_observations.get("partial"))
    path_available = bool(path_checks["path_exists"] and path_checks["is_dir"])
    integrity_problem_count = int(owned_problem_count) + int(root_access_problem_count) + int(active_root_write_problem_count) + int(namespace_observations.get("orphan_file_count") or 0)
    has_storage_problem = bool(errors or integrity_problem_count)
    if not path_available:
        status = "unavailable"
    elif has_storage_problem:
        status = "degraded"
    else:
        status = "available"

    cleanup_candidates_summary = {
        "mode": "read_only_observability",
        "count": int(namespace_observations.get("orphan_file_count") or 0),
        "samples": namespace_observations.get("samples") or [],
        "note": "Not a retention planner, not a deletion dry-run, no files are deleted or auto-owned.",
    }

    summary = {
        "status": status,
        "ok": status == "available",
        "available": path_available,
        "checked_at": checked_at,
        "checked_at_utc": checked_at,
        "checked_at_system": format_system_iso(datetime.fromisoformat(checked_at.removesuffix("Z")), timezone_context(db)),
        "storage_contract": storage_contract(),
        "container_runtime_storage_root": str(root),
        "container_recordings_namespace_root": str(root / KMVMS_RECORDINGS_NAMESPACE),
        "storage_namespace": KMVMS_RECORDINGS_NAMESPACE,
        "storage_root": str(root),
        "kmvms_namespace_root": str(root / KMVMS_RECORDINGS_NAMESPACE),
        "scan_mode": namespace_observations.get("scan_mode") or SCAN_MODE_METADATA_ONLY,
        "scan_limited": scan_limited,
        "partial": partial,
        "partial_reason": namespace_observations.get("partial_reason"),
        "warnings": warnings[:MAX_SAMPLE_ITEMS],
        "errors": errors[:MAX_SAMPLE_ITEMS],
        "capacity": capacity,
        "mount_status": {
            "path_available": path_available,
            "filesystem_probe_status": capacity.get("filesystem_probe_status"),
            "mount_point": path_checks.get("storage_root_realpath"),
        },
        "storage_path_checks": path_checks,
        "owned_archive": {
            "kmvms_owned_archive_bytes": int(owned_archive_size),
            "kmvms_owned_archive_size_bytes": int(owned_archive_size),
            "kmvms_owned_segments_count": int(sum(status_counts.values())),
            "kmvms_owned_existing_file_count": int(owned_existing_count),
            "kmvms_owned_missing_file_count": int(owned_missing_count),
            "kmvms_owned_root_unavailable_count": int(root_access_problem_count),
            "kmvms_active_root_write_problem_count": int(active_root_write_problem_count),
            "kmvms_owned_root_unavailable_segments_count": int(owned_root_unavailable_count),
            "kmvms_owned_root_unresolved_count": int(owned_root_unresolved_count),
            "kmvms_owned_problem_file_count": int(owned_problem_count),
            "skipped_foreign_metadata_rows": int(skipped_foreign_metadata),
            "deleted_metadata_rows_excluded": int(deleted_metadata_rows),
        },
        "camera_usage": sorted(camera_usage.values(), key=lambda item: item.get("camera_id") or 0),
        "segment_status_counts": dict(status_counts),
        "recording_status_counts": dict(status_counts),
        "integrity_status_counts": dict(integrity_counts),
        "reconciliation_status_counts": dict(reconciliation_counts),
        "container_format_counts": dict(container_counts),
        "file_extension_counts": dict(extension_counts),
        "reconciliation_summary": {
            "missing_file_count": int(owned_missing_count),
            "root_unavailable_count": int(root_access_problem_count),
            "active_root_write_problem_count": int(active_root_write_problem_count),
            "root_unavailable_segment_count": int(owned_root_unavailable_count),
            "root_unresolved_count": int(owned_root_unresolved_count),
            "invalid_path_count": int(invalid_path_count),
            "path_outside_storage_count": int(path_outside_count),
            "orphan_file_count": int(namespace_observations.get("orphan_file_count") or 0),
            "foreign_unknown_count": int(namespace_observations.get("foreign_unknown_count") or 0),
            "deleted_files_count": 0,
            "deleted_product_metadata_count": 0,
        },
        "cleanup_candidates_summary": cleanup_candidates_summary,
        "namespace_observations": namespace_observations,
        "archive_roots": archive_roots,
        "volume_groups": _build_volume_groups(db, archive_root_rows, archive_roots),
        "migration": bounded_migration_summary(db),
    }
    summary["reconciliation_summary"]["problem_details"] = _storage_problem_details(
        summary["reconciliation_summary"],
        namespace_observations,
    )
    from app.services.retention_automation import low_disk_policy_status

    summary["auto_free_space_policy"] = low_disk_policy_status(db)
    summary["storage_operations"] = _build_storage_operations_summary(db, summary)
    if write_audit:
        _maybe_audit_storage_transition(db, summary, actor=audit_actor)
    return summary


def _display_storage_contract() -> dict:
    current = storage_contract()
    return {
        "archive_primary_path": current.get("archive_host_path"),
        "archive_primary_path_source": "host_bind_env" if current.get("archive_host_path") else "configured_archive_root",
        "storage_namespace": current.get("storage_namespace"),
        "relative_recording_path_contract": current.get("relative_recording_path_contract"),
        "storage_editable": False,
        "storage_change_requires": current.get("storage_change_requires"),
    }


def _metadata_problem_key(value: str | None) -> str | None:
    normalized = str(value or "").strip().lower()
    if normalized == "storage_unavailable":
        return "root_unavailable"
    return normalized if normalized in METADATA_PROBLEM_STATUSES else None


def _metadata_usage_aggregates(db: Session, cameras: dict[int, Camera], *, facts=None) -> dict:
    if facts is None:
        facts = archive_metadata_facts(db)
    grouped = (
        (row.root_id, row.camera_id, row.segment_count, row.used_bytes, row.oldest, row.newest,
         row.checked_at, row.camera_snapshot)
        for row in facts if row.segment_count
    )
    problem_rows = archive_problem_rows(facts)

    roots: dict[str, dict] = {}
    camera_usage: dict[int, dict] = {
        camera_id: {**_empty_camera_usage(camera), "existing_file_count": None, "evidence_status": "metadata_only"}
        for camera_id, camera in cameras.items()
        if camera.deleted_at is None
    }
    total_count = 0
    total_bytes = 0
    last_reconciliation_at = None
    for root_id, camera_id, count, size_bytes, oldest, newest, checked_at, camera_snapshot in grouped:
        count = int(count or 0)
        size_bytes = int(size_bytes or 0)
        total_count += count
        total_bytes += size_bytes
        if checked_at is not None and (last_reconciliation_at is None or checked_at > last_reconciliation_at):
            last_reconciliation_at = checked_at
        root_key = str(root_id or "unresolved")
        root = roots.setdefault(
            root_key,
            {
                "segments_count": 0,
                "metadata_file_count": 0,
                "existing_file_count": None,
                "missing_file_count": 0,
                "inaccessible_file_count": 0,
                "root_resolution_problem_count": 0,
                "problem_file_count": 0,
                "size_bytes": 0,
                "evidence_status": "metadata_only",
            },
        )
        root["segments_count"] += count
        root["metadata_file_count"] += count
        root["size_bytes"] += size_bytes

        row = camera_usage.setdefault(
            int(camera_id),
            {**_empty_camera_usage(cameras.get(int(camera_id))), "existing_file_count": None, "evidence_status": "metadata_only"},
        )
        camera = cameras.get(int(camera_id))
        row["camera_id"] = int(camera_id)
        row["camera_deleted"] = camera is None or camera.deleted_at is not None
        row["camera_name"] = _safe_camera_usage_label(
            camera.name if camera is not None and camera.deleted_at is None else None,
            TECHNICAL_DELETED_CAMERA_RE.sub("", str(camera.name)) if camera else None,
            camera_snapshot,
            fallback=f"Camera {camera_id}",
        )
        row["recording_count"] += count
        row["segment_count"] += count
        row["size_bytes"] += size_bytes
        if oldest is not None and (row.get("oldest_recording_at") is None or oldest < row["oldest_recording_at"]):
            row["oldest_recording_at"] = oldest
        if newest is not None and (row.get("newest_recording_at") is None or newest > row["newest_recording_at"]):
            row["newest_recording_at"] = newest

    problem_totals = Counter()
    for root_id, camera_id, status, count in problem_rows:
        key = _metadata_problem_key(status)
        if not key:
            continue
        count = int(count or 0)
        problem_totals[key] += count
        root = roots.setdefault(
            str(root_id or "unresolved"),
            {
                "segments_count": 0,
                "metadata_file_count": 0,
                "existing_file_count": None,
                "missing_file_count": 0,
                "inaccessible_file_count": 0,
                "root_resolution_problem_count": 0,
                "problem_file_count": 0,
                "size_bytes": 0,
                "evidence_status": "metadata_only",
            },
        )
        root["problem_file_count"] += count
        if key == "missing_file":
            root["missing_file_count"] += count
        if key == "root_unresolved":
            root["root_resolution_problem_count"] += count
        camera = camera_usage.setdefault(
            int(camera_id),
            {**_empty_camera_usage(cameras.get(int(camera_id))), "existing_file_count": None, "evidence_status": "metadata_only"},
        )
        camera["problem_file_count"] += count
        if key == "missing_file":
            camera["missing_file_count"] += count
        camera["problem_counts"][key] = int(camera["problem_counts"].get(key) or 0) + count
        camera["reconciliation_status_counts"][str(status)] = (
            int(camera["reconciliation_status_counts"].get(str(status)) or 0) + count
        )

    for row in camera_usage.values():
        for field in ("oldest_recording_at", "newest_recording_at"):
            if isinstance(row.get(field), datetime):
                row[field] = row[field].isoformat() + "Z"

    deleted_rows = sum(int(row.deleted_rows) for row in facts)
    foreign_rows = sum(int(row.foreign_rows) for row in facts)
    return {
        "roots": roots,
        "camera_usage": sorted(camera_usage.values(), key=lambda item: int(item.get("camera_id") or 0)),
        "total_count": total_count,
        "total_bytes": total_bytes,
        "problem_totals": problem_totals,
        "last_reconciliation_at": last_reconciliation_at,
        "deleted_rows": deleted_rows,
        "foreign_rows": foreign_rows,
    }


def build_lightweight_storage_monitoring_summary(db: Session, *, include_usage: bool = True) -> dict:
    from app.services.archive_integrity import latest_integrity_summary_for_status

    checked_at = _utc_now()
    root_rows = (
        db.query(ArchiveRoot)
        .filter(ArchiveRoot.retired_at.is_(None))
        .order_by(ArchiveRoot.is_active.desc(), ArchiveRoot.updated_at.desc(), ArchiveRoot.id.asc())
        .all()
    )
    archive_facts = archive_metadata_facts(db) if include_usage else None
    metadata = (_metadata_usage_aggregates(db, {
        camera.id: camera for camera in db.query(Camera).order_by(Camera.id.asc()).all()
    }, facts=archive_facts) if include_usage else None)
    archive_roots = []
    for root_row in root_rows:
        public = archive_root_public_status(root_row, include_path=True)
        for field in ("problem", "problem_category", "read_problem", "write_problem"):
            if public.get(field):
                public[field] = safe_reason_code(public.get(field), fallback="archive_root_access_problem")
        if metadata is None:
            archive_roots.append(public)
            continue
        usage = dict(metadata["roots"].get(str(root_row.id)) or {})
        usage.setdefault("segments_count", 0)
        usage.setdefault("metadata_file_count", 0)
        usage.setdefault("existing_file_count", None)
        usage.setdefault("missing_file_count", 0)
        usage.setdefault("inaccessible_file_count", 0)
        usage.setdefault("root_resolution_problem_count", 0)
        usage.setdefault("problem_file_count", 0)
        usage.setdefault("size_bytes", 0)
        usage.setdefault("evidence_status", "metadata_only")
        expected_unmounted_empty_root = bool(
            not root_row.is_active and not usage["segments_count"] and public.get("requires_activation")
        )
        root_access_problem = bool(public.get("read_access_state") != "available" and not expected_unmounted_empty_root)
        usage["root_access_problem_count"] = 1 if root_access_problem else 0
        usage["root_access_problem"] = public.get("read_problem") if root_access_problem else None
        archive_roots.append({**public, **usage})

    active_root = next((row for row in archive_roots if row.get("is_active")), None)
    active_row = next((row for row in root_rows if bool(row.is_active)), None)
    runtime_root = archive_root_runtime_path(active_row) if active_row is not None else _storage_root_path()
    path_checks = _path_checks(runtime_root)
    path_checks.pop("storage_root_realpath", None)
    capacity, capacity_error = _capacity(runtime_root) if path_checks["path_exists"] and path_checks["is_dir"] else (
        {
            "total_bytes": None,
            "used_bytes": None,
            "free_bytes": None,
            "available_bytes": None,
            "filesystem_probe_status": "storage_unavailable",
        },
        path_checks.get("last_error"),
    )
    problem_totals = metadata["problem_totals"] if metadata is not None else {}
    durable_integrity = latest_integrity_summary_for_status(db)
    durable_counts = dict(durable_integrity.get("category_counts") or {})
    root_access_problem_count = sum(int(item.get("root_access_problem_count") or 0) for item in archive_roots)
    active_root_write_problem_count = sum(
        1 for item in archive_roots if item.get("is_active") and item.get("write_access_state") != "available"
    )
    known_problem_count = int(durable_integrity.get("problem_count") or 0) + active_root_write_problem_count
    path_available = bool(path_checks["path_exists"] and path_checks["is_dir"])
    status = "unavailable" if not path_available else "degraded" if capacity_error or known_problem_count else "available"
    evidence_status = str(durable_integrity.get("evidence_status") or "not_checked")
    last_checked = durable_integrity.get("last_checked_at")
    reconciliation_summary = {
        "status": durable_integrity.get("status") or "not_run",
        "evidence_status": evidence_status,
        "source": "durable_archive_integrity_scan",
        "scan_id": durable_integrity.get("scan_id"),
        "active": bool(durable_integrity.get("active")),
        "phase": durable_integrity.get("phase"),
        "checked_count": int(durable_integrity.get("checked_count") or 0),
        "failed_count": int(durable_integrity.get("failed_count") or 0),
        "last_checked_at": last_checked,
        "missing_file_count": int(durable_counts.get("missing_file") or 0),
        "root_unavailable_count": int(durable_counts.get("storage_unavailable") or 0),
        "active_root_write_problem_count": active_root_write_problem_count,
        "root_unresolved_count": int(durable_counts.get("root_unresolved") or 0),
        "invalid_path_count": int(durable_counts.get("invalid_path") or 0),
        "path_outside_storage_count": int(durable_counts.get("path_outside_storage") or 0),
        "orphan_file_count": int(durable_counts.get("orphan_file") or 0),
        "foreign_unknown_count": int(
            sum(
                int(durable_counts.get(key) or 0)
                for key in ("foreign_file", "unknown_file", "legacy_archive_file", "pre_metadata_km_vms_file")
            )
        ),
        "problem_file_count": known_problem_count,
        "category_counts": durable_counts,
        "problem_details": {
            "evidence_status": evidence_status,
            "categories": [
                {"reason": str(reason), "count": int(count)}
                for reason, count in sorted(durable_counts.items())
                if int(count) > 0
            ][:MAX_SAMPLE_ITEMS],
            "samples": [],
            "raw_absolute_paths_included": False,
        },
    }
    summary = {
        "status": status,
        "ok": status == "available",
        "available": path_available,
        "checked_at": checked_at,
        "checked_at_utc": checked_at,
        "checked_at_system": format_system_iso(
            datetime.fromisoformat(checked_at.removesuffix("Z")),
            timezone_context(db),
        ),
        "storage_contract": _display_storage_contract(),
        "storage_namespace": KMVMS_RECORDINGS_NAMESPACE,
        "scan_mode": "not_run_recurring_status",
        "scan_limited": False,
        "partial": evidence_status not in {"completed", "running"},
        "partial_reason": "explicit_integrity_scan_required" if evidence_status in {"not_checked", "stale"} else None,
        "warnings": ["storage_metadata_problems_present"] if known_problem_count else [],
        "errors": ["storage_capacity_probe_failed"] if capacity_error else [],
        "capacity": capacity,
        "mount_status": {
            "path_available": path_available,
            "filesystem_probe_status": capacity.get("filesystem_probe_status"),
        },
        "storage_path_checks": path_checks,
        "owned_archive": {
            "kmvms_owned_archive_bytes": int(metadata["total_bytes"]) if metadata is not None else None,
            "kmvms_owned_archive_size_bytes": int(metadata["total_bytes"]) if metadata is not None else None,
            "kmvms_owned_segments_count": int(metadata["total_count"]) if metadata is not None else None,
            "kmvms_owned_existing_file_count": None,
            "kmvms_owned_missing_file_count": int(problem_totals.get("missing_file") or 0),
            "kmvms_owned_root_unavailable_count": root_access_problem_count,
            "kmvms_active_root_write_problem_count": active_root_write_problem_count,
            "kmvms_owned_root_unavailable_segments_count": None,
            "kmvms_owned_root_unresolved_count": int(problem_totals.get("root_unresolved") or 0),
            "kmvms_owned_problem_file_count": known_problem_count,
            "skipped_foreign_metadata_rows": int(metadata["foreign_rows"]) if metadata is not None else None,
            "deleted_metadata_rows_excluded": int(metadata["deleted_rows"]) if metadata is not None else None,
            "evidence_status": "metadata_only" if include_usage else "not_requested",
        },
        "camera_usage": metadata["camera_usage"] if metadata is not None else None,
        "reconciliation_summary": reconciliation_summary,
        "cleanup_candidates_summary": None,
        "namespace_observations": None,
        "archive_roots": archive_roots,
        "volume_groups": _build_volume_groups(db, root_rows, archive_roots) if include_usage else None,
        "operation_summaries": operation_summaries(db) if include_usage else None,
    }
    from app.services.retention_automation import low_disk_policy_status

    summary["auto_free_space_policy"] = low_disk_policy_status(db)
    if include_usage:
        summary["storage_operations"] = _build_storage_operations_summary(db, summary, archive_facts=archive_facts)
    if active_root is None:
        summary["status"] = "unavailable"
        summary["ok"] = False
        summary["available"] = False
    return summary
