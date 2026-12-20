from __future__ import annotations

import errno
import hashlib
import copy
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from recorder_core.contracts import (
    OWNERSHIP_KM_VMS,
    METADATA_SOURCE_RECORDER,
    SEGMENT_STATUS_WRITING,
    SEGMENT_STATUS_FINALIZED,
    SEGMENT_STATUS_FAILED,
    SEGMENT_STATUS_STALE_WRITING,
    STORAGE_NAMESPACE,
    DEFAULT_ARCHIVE_ROOT_ID,
    RECORDING_FORMATS,
    DEFAULT_RECORDING_FORMAT,
    FORMAT_METADATA,
    RETENTION_SIGNAL_TYPE,
    RETENTION_SIGNAL_SCOPE,
    RETENTION_SIGNAL_SCOPE_JSON,
    RETENTION_SIGNAL_SCOPE_KEY,
    RECORDER_RECEIPT_CONTRACT_VERSION,
    RECEIPT_FINGERPRINT_CHUNK_BYTES,
    SEGMENT_METADATA_BATCH_SIZE,
    SEGMENT_DISCOVERY_REFRESH_SECONDS,
    WATCHED_SEGMENT_RECONCILE_SECONDS,
    RecorderState,
    UNSET,
    ERROR_CLEARING_STATES,
    EXIT_CODE_CLEARING_STATES,
)
from recorder_core.job_store import RecordingJobStore
from recorder_core.event_recording import Decision, Episode, ai_policy, event_policy, timestamp
from recorder_core.recording_schedule import notification_gate, schedule_decision, schedule_policy
from recorder_core.group_recording import GroupWindow, group_buffer_policy, group_config, source_activity, source_triggers
from recorder_core.ai_supervisor import AI_KINDS, AiSupervisor
from recorder_core.ai_camera_view import view_kind as ai_view_kind
from recorder_core.ai_event_outbox import AiEventOutbox
from recorder_core.linked_recording import (
    Intent, cutoff as recording_cutoff, link_configured, link_status, linked_policy,
    origin_intent, present as camera_present, resolve_links,
)
from recorder_core.event_buffer import BufferedCamera, BufferedWriter, PacketBudget
from recorder_core.live_relay import RecorderRelay
from recorder_core.segment_time import (
    SEGMENT_FILENAME_CLOCK, SEGMENT_LABEL_MAX_BYTES, SEGMENT_STAMP, parse_segment_start_time, recording_zone,
)
from recorder_core.media_process import local_media_inputs, media_command
from recorder_core.archive_destination import (
    ArchiveMountUnavailable, Destination, Route, RUNTIME_ROOTS, archive_mount_configuration,
    mounted_paths, mounted_secondary_root, probe_write,
    secondary_write_state, select_route, writer_disk_problem,
)
from recorder_core.storage_activation import recording_start_allowed
from recorder_core.segment_accounting import SegmentAccounting, bounded_file_fingerprint, receipt_object_identity
from recorder_core.segment_directory import SegmentDirectoryWatch
from recorder_core.segment_recovery import ClosedSegment, inspect_closed_segment
from recorder_core.segment_repair import SegmentRepairQueue
from recorder_core.startup_recovery import StartupSegmentRecovery

DATABASE_URL = os.getenv("DATABASE_URL")
STORAGE_ROOT = Path(os.getenv("STORAGE_ROOT", "/storage/archive"))
OFFLINE_ARCHIVE_MOUNTS, ARCHIVE_VOLUME_EVIDENCE = archive_mount_configuration()
FFMPEG_LOGLEVEL = os.getenv("FFMPEG_LOGLEVEL", "warning")
DEFAULT_RECORD_STREAM = os.getenv("DEFAULT_RECORD_STREAM", "main").lower()
LOOP_INTERVAL_SECONDS = 5
STOP_TIMEOUT_SECONDS = 15
STDERR_TAIL_LINES = 80
MAX_ERROR_LENGTH = 2000
BACKOFF_STEPS_SECONDS = (10, 20, 30, 60, 120)
STARTUP_CONFIRM_SECONDS = 5
MEDIA_STALL_SECONDS = 60
MEDIA_STALL_SAMPLES = 2
RECOVERY_STABLE_SECONDS = 60
BLOCKED_RETRY_SECONDS = 300
MEDIA_PROGRESS_HEARTBEAT_GRACE_SECONDS = MEDIA_STALL_SECONDS

if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is required")

if STORAGE_ROOT.as_posix() not in OFFLINE_ARCHIVE_MOUNTS:
    STORAGE_ROOT.mkdir(parents=True, exist_ok=True)

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
RECORDER_INSTANCE_ID = os.getenv("RECORDER_INSTANCE_ID") or f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
RECORDER_STARTED_AT = time.time()
shared_recording_window = GroupWindow()



ERROR_INVALID_RTSP = "invalid_rtsp"
ERROR_NETWORK_TIMEOUT = "network_timeout"
ERROR_AUTH_FAILED = "auth_failed"
ERROR_FFMPEG_NOT_FOUND = "ffmpeg_not_found"
ERROR_STORAGE_UNAVAILABLE = "storage_unavailable"
ERROR_PERMISSION_DENIED = "permission_denied"
ERROR_PROCESS_CRASHED = "process_crashed"
ERROR_PROCESS_START_FAILED = "process_start_failed"
ERROR_DUPLICATE_PROCESS = "duplicate_process_prevented"
ERROR_UNKNOWN_FFMPEG = "unknown_ffmpeg_error"
ERROR_STALE_SEGMENT = "recording_segment_not_rotating"
ERROR_MEDIA_STALLED = "recording_media_stalled"

running = True
jobs: dict[int, "RecordingJob"] = {}
segment_repairs = SegmentRepairQueue()
event_buffer_budget = PacketBudget()
AI_EVENT_ROOT = os.getenv("AI_EVENT_ROOT")
ai_events = AiEventOutbox(AI_EVENT_ROOT)
local_ai = AiSupervisor(event_sink=ai_events)
AI_GPU_ALLOWED = (os.getenv("LIVE_HWACCEL_MODE", "auto").lower() not in {"off", "disabled", "false", "0"}
                  and any(Path("/dev/dri").glob("renderD*")))
last_runtime_mapping_log_key: tuple[str, str, str] | None = None


@dataclass
class RecordingJob:
    camera_id: int
    camera_name: str
    folder_name: str
    recording_mode: str
    enabled: bool
    state: str = RecorderState.IDLE
    process: subprocess.Popen | BufferedWriter | None = None
    photo_relay: RecorderRelay | None = field(default=None, init=False)
    pid: int | None = None
    started_at: float | None = None
    stopped_at: float | None = None
    last_state_change_at: float = field(default_factory=time.time)
    last_error: str | None = None
    last_error_type: str | None = None
    last_exit_code: int | None = None
    restart_count: int = 0
    retry_count: int = 0
    last_retry_at: float | None = None
    next_retry_at: float | None = None
    current_output_path: str | None = None
    db_job_id: str | None = None
    pending_db_job_id: str | None = None
    source_stream: str | None = None
    recording_format: str = DEFAULT_RECORDING_FORMAT
    format_change_target: str | None = None
    format_change_anchor: str | None = None
    format_change_requested_epoch: float | None = None
    format_change_retry_at: float = 0
    segment_baseline_paths: set[str] = field(default_factory=set)
    known_segment_paths: set[str] = field(default_factory=set)
    segment_directory_signature: tuple | None = None
    segment_directory_checked_at: float = 0
    segment_directory_watch: SegmentDirectoryWatch | None = None
    segment_discovery_cache: dict[str, Path] = field(default_factory=dict)
    processed_segment_names: set[str] = field(default_factory=set)
    archive_root_id: str | None = None
    archive_root_path: Path = STORAGE_ROOT
    config_signature: tuple[Any, ...] | None = None
    stderr_tail: deque[str] = field(default_factory=lambda: deque(maxlen=STDERR_TAIL_LINES))
    stderr_thread: threading.Thread | None = None
    stale_recovery_count: int = 0
    last_stale_recovery_at: float | None = None
    last_media_progress_at: float | None = None
    current_media_size: int = 0
    current_media_relative_path: str | None = None
    stalled_samples: int = 0
    stable_progress_since: float | None = None
    waiting_for_storage_activation: bool = False
    archive_target_problem: str | None = None
    storage_route: Route | None = None
    storage_writer_unavailable: bool = False
    storage_route_report: dict | None = field(default_factory=dict)
    event_episode: Episode = field(default_factory=Episode)
    event_decision: Decision | None = None
    link_intent: Intent | None = None
    group_window: GroupWindow | None = None
    group_writer_episode: tuple[int, float] | None = None
    group_writer_triggers: set[tuple[float, str]] = field(default_factory=set)
    event_buffer: BufferedCamera | None = None
    event_buffer_signature: tuple | None = None
    ai_generation: str | None = None
    ai_status: dict | None = None

    def set_state(self, state: str, error: str | None = None, error_type: str | None = None) -> None:
        if self.state != state:
            self.last_state_change_at = time.time()
        self.state = state
        if error is not None:
            self.last_error = truncate_error(redact_text(error))
        elif state in ERROR_CLEARING_STATES:
            self.last_error = None
        if error_type is not None:
            self.last_error_type = error_type
        elif state in ERROR_CLEARING_STATES:
            self.last_error_type = None
        if state in EXIT_CODE_CLEARING_STATES and error is None:
            self.last_exit_code = None

    def status_payload(self) -> dict[str, Any]:
        return {
            "camera_id": self.camera_id,
            "camera_name": self.camera_name,
            "state": self.state,
            "pid": self.pid,
            "started_at": iso_ts(self.started_at),
            "stopped_at": iso_ts(self.stopped_at),
            "last_state_change_at": iso_ts(self.last_state_change_at),
            "last_error": self.last_error,
            "last_error_type": self.last_error_type,
            "last_exit_code": self.last_exit_code,
            "restart_count": self.restart_count,
            "retry_count": self.retry_count,
            "last_retry_at": iso_ts(self.last_retry_at),
            "next_retry_at": iso_ts(self.next_retry_at),
            "current_output_path": self.current_output_path,
            "recording_mode": self.recording_mode,
            "enabled": self.enabled,
            "stale_recovery_count": self.stale_recovery_count,
            "last_stale_recovery_at": iso_ts(self.last_stale_recovery_at),
            "confirmed_recording": bool(
                self.state == RecorderState.RECORDING
                and self.last_media_progress_at
                and time.time() - self.last_media_progress_at <= MEDIA_PROGRESS_HEARTBEAT_GRACE_SECONDS
            ),
            "last_media_progress_at": iso_ts(self.last_media_progress_at),
        }


def now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def iso_ts(value: float | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")


def safe_name(value: str, *, max_bytes: int = 231) -> str:
    value = (value or "").strip()
    value = re.sub(r'[\x00-\x1f\x7f%\\\\/:*?"<>|]+', "_", value)
    value = re.sub(r"\s+", "_", value)
    value = re.sub(r"_+", "_", value)
    value = value[:120].encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    return value.strip("_") or "camera"


def truncate_error(value: str | None) -> str:
    text_value = str(value or "").strip()
    if len(text_value) <= MAX_ERROR_LENGTH:
        return text_value
    return text_value[-MAX_ERROR_LENGTH:]






def redact_text(value: str | None) -> str:
    if value is None:
        return ""
    text_value = str(value)
    # Recorder is a separate build context. Keep this contract in sync with the
    # API sanitizer; the cross-runtime behavioural test covers the shared cases.
    text_value = re.sub(r"((?:rtsps?|https?)://)([^@\s/]+)@", r"\1***@", text_value, flags=re.IGNORECASE)
    text_value = re.sub(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1***", text_value, flags=re.IGNORECASE)
    secret_keys = {
        "access_token", "refresh_token", "media_token", "token", "auth", "authorization",
        "credential", "credentials", "key", "password", "passwd", "secret", "signature",
    }
    text_value = re.sub(
        r"([?&]([^=&\s#]+)=)[^&\s#\"'<>]*",
        lambda match: match.group(1) + "***" if unquote_plus(match.group(2)).casefold() in secret_keys else match.group(0),
        text_value, flags=re.IGNORECASE,
    )
    text_value = re.sub(r"(postgresql(?:\+\w+)?://[^:\s/@]+):([^@\s]+)@", r"\1:***@", text_value, flags=re.IGNORECASE)
    text_value = re.sub(r"((?:Cookie|Set-Cookie):\s*)[^\r\n]+", r"\1***", text_value, flags=re.IGNORECASE)
    return text_value


def sanitize_metadata(value: Any) -> Any:
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if re.search(r"(password|secret|token|authorization|jwt|encryption_key|key|credential|cookie)", str(key), re.IGNORECASE):
                result[str(key)] = "***"
            else:
                result[str(key)] = sanitize_metadata(item)
        return result
    if isinstance(value, list):
        return [sanitize_metadata(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_metadata(item) for item in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_text(str(value))


def log_event(level: str, event: str, **fields: Any) -> None:
    payload = {
        "ts": now_iso(),
        "level": level,
        "event": event,
        **sanitize_metadata(fields),
    }
    print("[RECORDER] " + json.dumps(payload, ensure_ascii=False, sort_keys=True), flush=True)


def write_audit_event(
    *,
    event_type: str,
    severity: str = "info",
    message: str,
    message_en: str | None = None,
    target_type: str = "camera",
    camera_id: int | None = None,
    camera_name: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    sanitized_metadata = sanitize_metadata(metadata or {})
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO audit_events (
                        id,
                        created_at,
                        actor_user_id,
                        actor_username,
                        actor_role,
                        category,
                        event_type,
                        severity,
                        message_ru,
                        message_en,
                        target_type,
                        target_id,
                        target_name,
                        metadata,
                        ip_address,
                        user_agent
                    )
                    VALUES (
                        :id,
                        timezone('UTC', NOW()),
                        NULL,
                        'recorder',
                        'system',
                        'recorder',
                        :event_type,
                        :severity,
                        :message_ru,
                        :message_en,
                        :target_type,
                        :target_id,
                        :target_name,
                        CAST(:metadata AS JSON),
                        NULL,
                        NULL
                    )
                    """
                ),
                {
                    "id": str(uuid.uuid4()),
                    "event_type": f"recorder.{event_type}",
                    "severity": severity if severity in {"info", "warning", "error", "security"} else "info",
                    "message_ru": redact_text(message),
                    "message_en": redact_text(message_en or message),
                    "target_type": target_type,
                    "target_id": str(camera_id) if camera_id is not None else None,
                    "target_name": redact_text(camera_name) if camera_name else None,
                    "metadata": json.dumps(sanitized_metadata, ensure_ascii=False),
                },
            )
    except Exception as exc:
        log_event("warning", "audit_write_failed", event_type=event_type, error=str(exc))


def ensure_recording_metadata_schema() -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS recording_jobs (
                    id VARCHAR(36) PRIMARY KEY,
                    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
                    camera_name_snapshot VARCHAR(255) NULL,
                    camera_folder_snapshot VARCHAR(255) NULL,
                    state VARCHAR(50) NOT NULL,
                    source_stream VARCHAR(20) NULL,
                    input_fingerprint VARCHAR(255) NULL,
                    recorder_instance_id VARCHAR(255) NULL,
                    started_at TIMESTAMP NOT NULL,
                    stopped_at TIMESTAMP NULL,
                    stop_reason TEXT NULL,
                    last_error TEXT NULL,
                    last_error_type VARCHAR(100) NULL,
                    ffmpeg_pid INTEGER NULL,
                    last_exit_code INTEGER NULL,
                    created_by VARCHAR(50) NOT NULL DEFAULT 'KM VMS',
                    ownership VARCHAR(50) NOT NULL DEFAULT 'KM VMS',
                    source VARCHAR(50) NOT NULL DEFAULT 'recorder',
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS recording_segments (
                    id SERIAL PRIMARY KEY,
                    job_id VARCHAR(36) NULL REFERENCES recording_jobs(id) ON DELETE SET NULL,
                    camera_id INTEGER NOT NULL REFERENCES cameras(id) ON DELETE CASCADE,
                    camera_name_snapshot VARCHAR(255) NULL,
                    camera_folder_snapshot VARCHAR(255) NULL,
                    file_path VARCHAR(1024) NOT NULL,
                    relative_path VARCHAR(1024) NULL,
                    started_at TIMESTAMP NOT NULL,
                    ended_at TIMESTAMP NULL,
                    duration_sec INTEGER DEFAULT 0 NOT NULL,
                    size_bytes BIGINT DEFAULT 0 NOT NULL,
                    stream_type VARCHAR(20) DEFAULT 'main' NOT NULL,
                    status VARCHAR(50) DEFAULT 'ready' NOT NULL,
                    error_message TEXT NULL,
                    ownership VARCHAR(50) DEFAULT 'KM VMS' NOT NULL,
                    source VARCHAR(50) DEFAULT 'recorder' NOT NULL,
                    archive_root_id VARCHAR(36) NULL,
                    archive_root_resolution_status VARCHAR(64) NULL,
                    archive_root_resolution_detail TEXT NULL,
                    archive_root_resolved_at TIMESTAMP NULL,
                    checksum VARCHAR(128) NULL,
                    storage_namespace VARCHAR(255) NULL,
                    container_format VARCHAR(32) NULL,
                    file_extension VARCHAR(16) NULL,
                    mime_type VARCHAR(100) NULL,
                    integrity_status VARCHAR(100) NULL,
                    integrity_error TEXT NULL,
                    last_integrity_check_at TIMESTAMP NULL,
                    file_size_verified_at TIMESTAMP NULL,
                    media_progress_at TIMESTAMP NULL,
                    file_mtime TIMESTAMP NULL,
                    content_probe_status VARCHAR(100) NULL,
                    cleanup_candidate BOOLEAN DEFAULT FALSE NULL,
                    cleanup_reason TEXT NULL,
                    reconciliation_status VARCHAR(100) NULL,
                    reconciliation_checked_at TIMESTAMP NULL,
                    finalized_at TIMESTAMP NULL,
                    deleted_at TIMESTAMP NULL,
                    deletion_reason TEXT NULL,
                    deleted_by VARCHAR(255) NULL,
                    deletion_source VARCHAR(100) NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
            )
        )
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS job_id VARCHAR(36) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS camera_name_snapshot VARCHAR(255) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS camera_folder_snapshot VARCHAR(255) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS relative_path VARCHAR(1024) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS error_message TEXT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS ownership VARCHAR(50) DEFAULT 'KM VMS' NOT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS source VARCHAR(50) DEFAULT 'recorder' NOT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS archive_root_id VARCHAR(36) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS archive_root_resolution_status VARCHAR(64) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS archive_root_resolution_detail TEXT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS archive_root_resolved_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS checksum VARCHAR(128) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS storage_namespace VARCHAR(255) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS container_format VARCHAR(32) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS file_extension VARCHAR(16) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS mime_type VARCHAR(100) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS integrity_status VARCHAR(100) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS integrity_error TEXT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS last_integrity_check_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS file_size_verified_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS media_progress_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS file_mtime TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS content_probe_status VARCHAR(100) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS cleanup_candidate BOOLEAN DEFAULT FALSE NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS cleanup_reason TEXT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS reconciliation_status VARCHAR(100) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS reconciliation_checked_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS finalized_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS deletion_reason TEXT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS deleted_by VARCHAR(255) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS deletion_source VARCHAR(100) NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL"))
        conn.execute(text("ALTER TABLE recording_segments ALTER COLUMN ended_at DROP NOT NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_jobs_camera_id ON recording_jobs (camera_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_jobs_state ON recording_jobs (state)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_jobs_started_at ON recording_jobs (started_at)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_jobs_ownership ON recording_jobs (ownership)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_job_id ON recording_segments (job_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_status ON recording_segments (status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_ownership ON recording_segments (ownership)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_archive_root_id ON recording_segments (archive_root_id)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_archive_root_resolution_status ON recording_segments (archive_root_resolution_status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_relative_path ON recording_segments (relative_path)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_job_relative_path ON recording_segments (job_id, relative_path)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_integrity_status ON recording_segments (integrity_status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_reconciliation_status ON recording_segments (reconciliation_status)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recording_segments_deleted_at ON recording_segments (deleted_at)"))
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS recorder_file_receipts (
                    id VARCHAR(36) PRIMARY KEY,
                    contract_version INTEGER DEFAULT 1 NOT NULL,
                    segment_id BIGINT NOT NULL UNIQUE,
                    job_id VARCHAR(36) NULL,
                    camera_id INTEGER NULL,
                    root_id VARCHAR(36) NOT NULL,
                    physical_identity VARCHAR(128) NULL,
                    relative_path VARCHAR(1024) NOT NULL,
                    state VARCHAR(24) NOT NULL,
                    object_identity VARCHAR(128) NOT NULL,
                    device_id VARCHAR(64) NULL,
                    inode VARCHAR(64) NULL,
                    size_bytes BIGINT DEFAULT 0 NOT NULL,
                    mtime_ns BIGINT DEFAULT 0 NOT NULL,
                    content_fingerprint VARCHAR(64) NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    finalized_at TIMESTAMP NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recorder_file_receipts_root_relative ON recorder_file_receipts (root_id, relative_path)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recorder_file_receipts_root_object ON recorder_file_receipts (root_id, object_identity)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recorder_file_receipts_state_finalized ON recorder_file_receipts (state, finalized_at)"))
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS recorder_runtime_status (
                    recorder_instance_id VARCHAR(255) PRIMARY KEY,
                    service_status VARCHAR(50) NOT NULL,
                    loop_state VARCHAR(100) NULL,
                    started_at TIMESTAMP NULL,
                    heartbeat_at TIMESTAMP NOT NULL,
                    active_jobs_count INTEGER DEFAULT 0 NOT NULL,
                    recording_cameras_count INTEGER DEFAULT 0 NOT NULL,
                    failed_cameras_count INTEGER DEFAULT 0 NOT NULL,
                    last_error TEXT NULL,
                    last_exit_code INTEGER NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL
                )
                """
            )
        )
        conn.execute(text("ALTER TABLE system_settings ADD COLUMN IF NOT EXISTS auto_free_space_cleanup_enabled BOOLEAN DEFAULT FALSE NOT NULL"))
        conn.execute(text("ALTER TABLE system_settings ADD COLUMN IF NOT EXISTS recording_suspended_by_low_disk BOOLEAN DEFAULT FALSE NOT NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_recorder_runtime_status_heartbeat_at ON recorder_runtime_status (heartbeat_at)"))
        conn.execute(
            text(
                """
                CREATE TABLE IF NOT EXISTS archive_roots (
                    id VARCHAR(36) PRIMARY KEY,
                    label VARCHAR(255) NOT NULL,
                    root_path VARCHAR(1024) NOT NULL UNIQUE,
                    storage_namespace VARCHAR(255) NOT NULL DEFAULT 'kmvms/recordings',
                    is_active BOOLEAN DEFAULT FALSE NOT NULL,
                    is_readable BOOLEAN DEFAULT TRUE NOT NULL,
                    is_writable BOOLEAN DEFAULT TRUE NOT NULL,
                    is_available BOOLEAN DEFAULT TRUE NOT NULL,
                    problem TEXT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL,
                    last_seen_at TIMESTAMP NULL,
                    retired_at TIMESTAMP NULL,
                    physical_identity VARCHAR(128) NULL,
                    retirement_status VARCHAR(50) NULL,
                    retirement_problem TEXT NULL
                )
                """
            )
        )
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_archive_roots_is_active ON archive_roots (is_active)"))
        conn.execute(text("ALTER TABLE archive_roots ADD COLUMN IF NOT EXISTS physical_identity VARCHAR(128) NULL"))
        conn.execute(text("ALTER TABLE archive_roots ADD COLUMN IF NOT EXISTS retirement_status VARCHAR(50) NULL"))
        conn.execute(text("ALTER TABLE archive_roots ADD COLUMN IF NOT EXISTS retirement_problem TEXT NULL"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_archive_roots_physical_identity ON archive_roots (physical_identity)"))
        conn.execute(text("CREATE INDEX IF NOT EXISTS ix_archive_roots_retirement_status ON archive_roots (retirement_status)"))
        conn.execute(
            text(
                """
                INSERT INTO archive_roots (
                    id, label, root_path, storage_namespace, is_active, is_readable, is_writable, is_available, created_at, updated_at, last_seen_at
                )
                VALUES (
                    :id, :label, :root_path, :namespace, TRUE, TRUE, TRUE, TRUE, NOW(), NOW(), NOW()
                )
                ON CONFLICT (id) DO NOTHING
                """
            ),
            {"id": DEFAULT_ARCHIVE_ROOT_ID, "label": "Default archive", "root_path": str(STORAGE_ROOT), "namespace": STORAGE_NAMESPACE},
        )


def selected_source_stream(row) -> str:
    preferred = (getattr(row, "default_record_stream", None) or DEFAULT_RECORD_STREAM).lower()
    return "sub" if preferred == "sub" else "main"


def input_fingerprint(row) -> str:
    input_url = choose_input_url(row)
    if not input_url:
        return "missing_input"
    sanitized = redact_text(input_url)
    match = re.match(r"^([a-z][a-z0-9+.-]*://)?([^/?#]+)([^?#]*)", sanitized, flags=re.IGNORECASE)
    if not match:
        return "configured_input"
    scheme = (match.group(1) or "").rstrip(":/")
    host = match.group(2).split("@")[-1]
    path = match.group(3) or ""
    return truncate_error(f"{scheme}:{host}{path}" if scheme else f"{host}{path}")[:255]


def recording_job_store() -> RecordingJobStore:
    return RecordingJobStore(
        engine, RECORDER_INSTANCE_ID, selected_source_stream, input_fingerprint,
        redact_text, truncate_error, log_event,
    )


def segment_accounting() -> SegmentAccounting:
    return SegmentAccounting(
        engine, DEFAULT_RECORD_STREAM, MEDIA_STALL_SECONDS,
        storage_relative_path, parse_segment_start_time, path_format_metadata,
        remember_processed_segment, redact_text, truncate_error, classify_error,
        log_event, write_audit_event,
    )


def create_recording_job(row, job: RecordingJob) -> str:
    return recording_job_store().create_recording_job(row, job)


def update_recording_job(
    job: RecordingJob,
    *,
    state: str | None = None,
    stop_reason: Any = UNSET,
    stopped: bool = False,
    last_error: Any = UNSET,
    last_error_type: Any = UNSET,
    ffmpeg_pid: Any = UNSET,
    last_exit_code: Any = UNSET,
    started_trigger: tuple[float, str] | None = None,
    group_triggers: tuple[tuple[float, str], ...] = (),
) -> None:
    recording_job_store().update_recording_job(
        job, state=state, stop_reason=stop_reason, stopped=stopped,
        last_error=last_error, last_error_type=last_error_type,
        ffmpeg_pid=ffmpeg_pid, last_exit_code=last_exit_code, started_trigger=started_trigger,
        group_triggers=group_triggers,
    )


def close_recording_job(job: RecordingJob, *, state: str, reason: str, error: str | None = None) -> None:
    has_current_error = bool(error)
    update_recording_job(
        job,
        state=state,
        stop_reason=reason,
        stopped=True,
        last_error=error if has_current_error else None,
        last_error_type=job.last_error_type if has_current_error else None,
        ffmpeg_pid=None,
        last_exit_code=job.last_exit_code if has_current_error else None,
    )
    job.db_job_id = None
    job.pending_db_job_id = None
    job.segment_baseline_paths.clear()
    job.known_segment_paths.clear()
    reset_segment_directory_watch(job)
    job.segment_discovery_cache.clear()
    job.processed_segment_names.clear()


def clear_recording_job_error(job: RecordingJob) -> None:
    recording_job_store().clear_recording_job_error(job)


def active_archive_root() -> tuple[str, Path]:
    global last_runtime_mapping_log_key
    try:
        with engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    SELECT id, root_path
                    FROM archive_roots
                    WHERE is_active = TRUE AND retired_at IS NULL
                    ORDER BY updated_at DESC, id ASC
                    LIMIT 1
                    """
                )
            ).first()
    except Exception as exc:
        log_event("error", "archive_root_read_failed", error=redact_text(str(exc)))
        raise RuntimeError("active_archive_root_lookup_failed") from exc
    if not row or not row.id:
        raise RuntimeError("active_archive_root_missing")
    configured_path = Path(str(row.root_path or STORAGE_ROOT))
    if configured_path.as_posix() != STORAGE_ROOT.as_posix():
        key = (str(row.id), configured_path.as_posix(), STORAGE_ROOT.as_posix())
        if key != last_runtime_mapping_log_key:
            last_runtime_mapping_log_key = key
            log_event(
                "info",
                "archive_root_runtime_path_mapped",
                archive_root_id=key[0],
                configured_path=key[1],
                runtime_path=key[2],
            )
    return str(row.id), STORAGE_ROOT


def selected_archive_root(row) -> tuple[str, Path]:
    root_id = getattr(row, "recording_archive_root_id", None)
    if not root_id:
        root, _ = active_archive_root()
        return root, mapped_archive_mount(root, True)
    with engine.connect() as conn:
        root = conn.execute(text("""
            SELECT id, is_active FROM archive_roots WHERE id = :root AND retired_at IS NULL
        """), {"root": root_id}).first()
    if not root:
        raise RuntimeError("camera_archive_root_unavailable")
    return root_id, mapped_archive_mount(root_id, root.is_active)


def mapped_archive_mount(root_id, is_primary, mounts=None):
    if not is_primary:
        return mounted_secondary_root(root_id, mounts)
    if STORAGE_ROOT.as_posix() in OFFLINE_ARCHIVE_MOUNTS or (
        STORAGE_ROOT == Path("/storage/archive")
        and STORAGE_ROOT.as_posix() not in (mounted_paths() if mounts is None else mounts)
    ):
        raise ArchiveMountUnavailable()
    return STORAGE_ROOT


secondary_low_disk_roots: set[str] = set()
writer_root_faults: dict[str, tuple[str, float]] = {}
archive_device_cache: dict[str, tuple[str | None, int]] = {}


def archive_destinations():
    """A single snapshot for all cameras, using only proven archive mounts."""
    with engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT id, is_active, physical_identity FROM archive_roots
             WHERE retired_at IS NULL AND retirement_status IS NULL
             ORDER BY is_active DESC, updated_at DESC, id
        """)).all()
        setting = conn.execute(text("""
            SELECT archive_failover_enabled, recording_suspended_by_low_disk, low_disk_suspended_physical_volume_id
              FROM system_settings ORDER BY id LIMIT 1
        """)).first()
    held_volume = (setting.low_disk_suspended_physical_volume_id
                   if setting and setting.recording_suspended_by_low_disk else None)
    default = next((str(row.id) for row in rows if row.is_active), None)
    mounts = mounted_paths()
    now = time.monotonic()
    targets = {}
    for row in rows:
        root_id = str(row.id)
        target = STORAGE_ROOT if row.is_active else RUNTIME_ROOTS / root_id.strip(".-").lower()
        try:
            path = mapped_archive_mount(root_id, row.is_active, mounts)
            # The persisted 1%/9% latch belongs to the original physical
            # volume, not whichever folder is now the primary archive.
            was_full = root_id in secondary_low_disk_roots or bool(held_volume and row.physical_identity == held_volume)
            problem, size, device = probe_write(path, STORAGE_NAMESPACE, was_full=was_full)
        except (OSError, RuntimeError):
            path, problem, size, device = None, "camera_archive_root_unavailable", 0, None
        writer_fault = writer_root_faults.get(root_id)
        if writer_fault and now >= writer_fault[1]:
            writer_root_faults.pop(root_id, None)
            writer_fault = None
        if writer_fault:
            problem = problem or writer_fault[0]
        if device is not None:
            archive_device_cache[root_id] = (row.physical_identity, device)
        elif root_id in archive_device_cache and archive_device_cache[root_id][0] == row.physical_identity:
            device = archive_device_cache[root_id][1]
        if problem == "camera_archive_root_low_disk":
            secondary_low_disk_roots.add(root_id)
        elif not problem:
            secondary_low_disk_roots.discard(root_id)
        targets[root_id] = Destination(root_id, row.physical_identity, path, size, device, problem,
                                       ARCHIVE_VOLUME_EVIDENCE.get(target.as_posix()))
    return default, targets, bool(setting and setting.archive_failover_enabled)


def archive_route_for(row, job, snapshot, clock):
    default, targets, allowed = snapshot
    primary_id = str(getattr(row, "recording_archive_root_id", None) or default or "")
    assigned = targets.get(primary_id)
    if assigned is None:
        assigned = Destination(primary_id, None, None, 0, None, "camera_archive_root_unavailable")
    previous = job.storage_route if job else None
    # Preserve proof of the source device across a mount disruption in this
    # process; never guess that an unknown mounted path is a different disk.
    if assigned.device is None and previous and previous.primary_id == primary_id and not previous.fallback \
            and previous.target and previous.target.device is not None:
        assigned = replace(assigned, device=previous.target.device)
    return select_route(assigned, targets, previous, allow_fallback=allowed, now=clock)


def writer_archive_root(row, job):
    route = job.storage_route
    if route is None:
        return selected_archive_root(row)
    default, targets, allowed = archive_destinations()
    if route.primary_id != str(getattr(row, "recording_archive_root_id", None) or default or ""):
        raise RuntimeError("camera_archive_root_unavailable")
    target = targets.get(route.target.root_id) if route.target else None
    if not target or not target.ready or (route.fallback and not allowed):
        raise RuntimeError((target.problem if target else None) or "camera_archive_root_unavailable")
    return target.root_id, target.path


def publish_storage_route(job, enabled):
    route = job.storage_route
    running = bool(job.process and job.process.poll() is None and job.db_job_id)
    actual = job.archive_root_id if running else None
    report = None
    if enabled and route and (route.problem or (actual and actual != route.primary_id)):
        target = route.target.root_id if route.target else None
        phase = ("blocked" if not target else "returning" if actual and target == route.primary_id
                 else "writing" if running and actual == target else "waiting")
        previous = job.storage_route_report or {}
        report = {"instance": RECORDER_INSTANCE_ID, "primary_root_id": route.primary_id, "effective_root_id": target,
                  "actual_root_id": actual, "job_id": job.db_job_id if running else None,
                  "status": phase, "reason": route.problem or previous.get("reason")}
    if job.storage_route_report == report:
        return
    with engine.begin() as conn:
        conn.execute(text("""
            UPDATE cameras SET recording_storage_state = NULLIF(
                COALESCE(CAST(:value AS jsonb), '{}'::jsonb) ||
                CASE WHEN recording_storage_state::jsonb ? 'removal_assignment'
                     THEN jsonb_build_object('removal_assignment', recording_storage_state -> 'removal_assignment')
                     ELSE '{}'::jsonb END, '{}'::jsonb)::json
             WHERE id = :id AND deleted_at IS NULL
                AND COALESCE(recording_storage_state::jsonb - 'removal_assignment', '{}'::jsonb)
                    IS DISTINCT FROM COALESCE(CAST(:value AS jsonb), '{}'::jsonb)
        """), {"id": job.camera_id, "value": json.dumps(report) if report is not None else None})
    job.storage_route_report = report


def write_target_problem(row, low_disk, cache=None):
    assigned = getattr(row, "recording_archive_root_id", None)
    global_problem = "critical_low_disk_recording_suspended" if low_disk else None
    if not assigned:
        return global_problem
    if cache is not None and assigned in cache:
        return cache[assigned]
    try:
        _, path = selected_archive_root(row)
        if path == STORAGE_ROOT:
            return global_problem  # The SQL event gate can differ from the current global sample.
        else:
            problem = secondary_write_state(path, STORAGE_NAMESPACE, was_full=assigned in secondary_low_disk_roots)
            if problem == "camera_archive_root_low_disk":
                secondary_low_disk_roots.add(assigned)
            elif not problem:
                secondary_low_disk_roots.discard(assigned)
    except Exception:
        problem = "camera_archive_root_unavailable"
    if cache is not None:
        cache[assigned] = problem
    return problem


def kmvms_recordings_root(root: Path | None = None) -> Path:
    path = (root or active_archive_root()[1]) / STORAGE_NAMESPACE
    path.mkdir(parents=True, exist_ok=True)
    return path


def current_segment_dir(camera_id: int, job_id: str, *, root: Path | None = None, zone=UTC) -> Path:
    now = datetime.now(zone)
    path = kmvms_recordings_root(root) / f"camera_{int(camera_id)}" / f"job_{safe_name(job_id)}" / now.strftime("%Y") / now.strftime("%m") / now.strftime("%d")
    path.mkdir(parents=True, exist_ok=True)
    return path


def normalize_recording_format(value: Any) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in RECORDING_FORMATS else DEFAULT_RECORDING_FORMAT


def read_recording_format_choice() -> tuple[str, str, float | None] | None:
    try:
        with engine.begin() as conn:
            row = conn.execute(text(
                "SELECT recording_format, recording_format_apply_mode, recording_format_requested_at "
                "FROM system_settings ORDER BY id ASC LIMIT 1"
            )).first()
    except Exception as exc:
        log_event("warning", "recording_format_read_failed", error=redact_text(str(exc)), action="keep_running_recordings")
        return None

    raw_value = row.recording_format if row else None
    recording_format = normalize_recording_format(raw_value)
    if raw_value is not None and str(raw_value or "").strip().lower() not in RECORDING_FORMATS:
        log_event("warning", "recording_format_invalid_fallback", value=redact_text(str(raw_value)), fallback=recording_format)
    mode = getattr(row, "recording_format_apply_mode", None) or "after_segment"
    requested = getattr(row, "recording_format_requested_at", None)
    if isinstance(requested, str):
        requested = datetime.fromisoformat(requested.replace("Z", "+00:00"))
    requested_epoch = requested.replace(tzinfo=UTC).timestamp() if requested is not None and requested.tzinfo is None else requested.timestamp() if requested is not None else None
    return recording_format, mode, requested_epoch


def read_recording_format() -> str:
    choice = read_recording_format_choice()
    return choice[0] if choice is not None else DEFAULT_RECORDING_FORMAT


def read_recording_suspended_by_low_disk() -> bool:
    try:
        with engine.begin() as conn:
            row = conn.execute(text("SELECT recording_suspended_by_low_disk FROM system_settings ORDER BY id ASC LIMIT 1")).first()
    except Exception as exc:
        log_event("warning", "low_disk_suspend_read_failed", error=redact_text(str(exc)))
        return False
    return bool(row and row.recording_suspended_by_low_disk)


def format_metadata(recording_format: str) -> dict[str, str]:
    return FORMAT_METADATA[normalize_recording_format(recording_format)]


def path_format_metadata(file_path: Path) -> dict[str, str]:
    suffix = file_path.suffix.lower()
    if suffix == ".mp4":
        return FORMAT_METADATA["mp4"]
    if suffix == ".mkv":
        return FORMAT_METADATA["mkv"]
    return {"container_format": suffix.lstrip(".") or "unknown", "file_extension": suffix, "mime_type": "application/octet-stream", "segment_format": "unknown"}


def build_segment_pattern(camera_id: int, camera_name: str, job_id: str, recording_format: str, *, root: Path | None = None, zone=UTC) -> str:
    dir_path = current_segment_dir(camera_id, job_id, root=root, zone=zone)
    extension = format_metadata(recording_format)["file_extension"]
    return str(dir_path / f"{segment_prefix(camera_id, camera_name)}{SEGMENT_FILENAME_CLOCK}{extension}")


def segment_prefix(camera_id: int, camera_name: str) -> str:
    return f"{safe_name(camera_name, max_bytes=SEGMENT_LABEL_MAX_BYTES)}-"


def expected_segment_dir(output_pattern: str | None) -> Path | None:
    if not output_pattern:
        return None
    return Path(output_pattern).parent


def storage_relative_path(path: Path, *, root: Path | None = None) -> str | None:
    try:
        return path.resolve().relative_to((root or STORAGE_ROOT).resolve()).as_posix()
    except Exception:
        return None


def capture_segment_baseline(output_pattern: str | None, camera_id: int, camera_name: str, *, root: Path | None = None) -> set[str]:
    dir_path = expected_segment_dir(output_pattern)
    if not dir_path or not dir_path.exists():
        return set()
    prefix = segment_prefix(camera_id, camera_name)
    baseline: set[str] = set()
    for file_path in dir_path.iterdir():
        if not file_path.name.startswith(prefix) or file_path.suffix.lower() not in {".mp4", ".mkv"}:
            continue
        rel_path = storage_relative_path(file_path, root=root)
        if rel_path:
            baseline.add(rel_path)
    return baseline


def segment_start_epoch(file_path: Path) -> float:
    return parse_segment_start_time(file_path).replace(tzinfo=UTC).timestamp()


def reset_segment_directory_watch(job: RecordingJob) -> None:
    watch, job.segment_directory_watch = job.segment_directory_watch, None
    if watch is not None:
        watch.close()
    job.segment_directory_signature = None


def discover_job_segments(job: RecordingJob) -> list[Path]:
    dir_path = expected_segment_dir(job.current_output_path)
    if not dir_path:
        reset_segment_directory_watch(job)
        return []
    try:
        stat = dir_path.stat()
    except (FileNotFoundError, NotADirectoryError):
        reset_segment_directory_watch(job)
        job.segment_discovery_cache.clear()
        return []
    signature = (str(dir_path), job.current_output_path, stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    now = time.monotonic()
    previous = job.segment_directory_signature
    replaced = previous is None or signature[:4] != previous[:4]
    if replaced:
        reset_segment_directory_watch(job)
        # Subscribe before the initial enumeration so a rotation during it is
        # still visible on the next pass.
        job.segment_directory_watch = SegmentDirectoryWatch.open(dir_path)
    watch = job.segment_directory_watch
    changes = watch.changes() if watch is not None else None
    lost = watch is not None and changes is None
    if lost:
        reset_segment_directory_watch(job)
        job.segment_directory_watch = SegmentDirectoryWatch.open(dir_path)
    period = WATCHED_SEGMENT_RECONCILE_SECONDS if watch is not None else SEGMENT_DISCOVERY_REFRESH_SECONDS
    reconcile = (replaced or lost or (signature != previous and not changes)
                 or now - job.segment_directory_checked_at >= period)

    # The writer still owns its original output after a camera rename.
    prefix = Path(job.current_output_path).name.split("%", 1)[0]
    if not prefix:
        return []

    def segment_name(name: str) -> bool:
        return name.startswith(prefix) and bool(SEGMENT_STAMP.search(name))

    if reconcile:
        names = set()
        pending = {}
        for path in dir_path.iterdir():
            if not segment_name(path.name):
                continue
            names.add(path.name)
            if path.name not in job.processed_segment_names and path.is_file():
                pending[path.name] = path
        # Retention must also release our references to files no longer present.
        job.processed_segment_names.intersection_update(names)
        parent = storage_relative_path(dir_path, root=job.archive_root_path)
        if parent is not None:
            job.known_segment_paths.intersection_update({f"{parent}/{name}" for name in names})
        job.segment_discovery_cache = pending
        job.segment_directory_checked_at = now
        if job.segment_directory_watch is None:
            job.segment_directory_watch = SegmentDirectoryWatch.open(dir_path)
    elif changes:
        parent = storage_relative_path(dir_path, root=job.archive_root_path)
        for name in changes:
            if not segment_name(name):
                continue
            path = dir_path / name
            if path.is_file():
                if name not in job.processed_segment_names:
                    job.segment_discovery_cache[name] = path
            else:
                job.segment_discovery_cache.pop(name, None)
                job.processed_segment_names.discard(name)
                if parent is not None:
                    job.known_segment_paths.discard(f"{parent}/{name}")
    job.segment_directory_signature = signature
    stamped = []
    for path in job.segment_discovery_cache.values():
        try:
            stamped.append((parse_segment_start_time(path), path.name, path))
        except ValueError:
            # Never fabricate a timestamp from mtime for a bad archive name.
            continue
    return [path for _, _, path in sorted(stamped)]


def remember_processed_segment(job: RecordingJob, file_path: Path) -> None:
    job.processed_segment_names.add(file_path.name)
    job.segment_discovery_cache.pop(file_path.name, None)
    rel_path = storage_relative_path(file_path, root=job.archive_root_path)
    if rel_path:
        job.known_segment_paths.discard(rel_path)


def create_segment_metadata_if_needed(job: RecordingJob, file_path: Path) -> None:
    return segment_accounting().create_segment_metadata_if_needed(job, file_path)


def update_writing_segment_progress(job: RecordingJob, file_path: Path) -> bool:
    return segment_accounting().update_writing_segment_progress(job, file_path)


def finalize_segment_path(job: RecordingJob, file_path: Path, *, verified_stat: os.stat_result | None = None,
                          verified_media: ClosedSegment | None = None) -> bool:
    rel_path = storage_relative_path(file_path, root=job.archive_root_path)
    if segment_repairs.contains(job.db_job_id, rel_path):
        return False
    return segment_accounting().finalize_segment_path(job, file_path, verified_stat=verified_stat,
                                                      verified_media=verified_media)


def mark_segment_failed(job: RecordingJob, rel_path: str, error: str) -> None:
    return segment_accounting().mark_segment_failed(job, rel_path, error)


def sync_segment_metadata_for_job(job: RecordingJob, *, progress_checked=None) -> None:
    if not job.db_job_id:
        return
    try:
        files = discover_job_segments(job)
        batch = files[:-1][:SEGMENT_METADATA_BATCH_SIZE - 1] + files[-1:]
        for file_path in batch:
            create_segment_metadata_if_needed(job, file_path)
        if files and (progress_checked is None or (job.db_job_id, files[-1]) not in progress_checked):
            update_writing_segment_progress(job, files[-1])
        for file_path in batch[:-1]:
            finalize_segment_path(job, file_path)
    except Exception as exc:
        log_event("warning", "metadata_update_failed", camera_id=job.camera_id, camera_name=job.camera_name, db_job_id=job.db_job_id, error=str(exc))


def segment_duration_seconds_for_row(row) -> int:
    return max(int(row.segment_minutes or 5), 1) * 60


def stale_segment_after_seconds(row) -> int:
    return segment_duration_seconds_for_row(row) + 300


def current_writing_segment(job: RecordingJob) -> Path | None:
    files = discover_job_segments(job)
    if not files:
        return None
    return files[-1]


def format_change_ready(job: RecordingJob, target: str, mode: str, requested_epoch: float | None) -> bool:
    if mode == "immediate":
        return True
    current = current_writing_segment(job)
    if job.format_change_target != target or job.format_change_requested_epoch != requested_epoch:
        job.format_change_target = target
        job.format_change_requested_epoch = requested_epoch
        job.format_change_anchor = None
    if current is None:
        return False
    # FFmpeg and this process share TZ. Convert its filename-local timestamp to
    # an epoch, not to the operator's display timezone. A boundary that happened
    # between saving settings and this loop must not incur another full segment.
    if requested_epoch is not None and segment_start_epoch(current) >= requested_epoch:
        return True
    current_name = str(current)
    if job.format_change_anchor is None:
        job.format_change_anchor = current_name
        return False
    return current_name != job.format_change_anchor


def current_segment_age_seconds(file_path: Path) -> int:
    return max(0, int(time.time() - segment_start_epoch(file_path)))


def handle_stale_current_segment(row, job: RecordingJob) -> bool:
    if not job.process or job.process.poll() is not None:
        return False
    file_path = (job.archive_root_path / job.current_media_relative_path) if job.current_media_relative_path else current_writing_segment(job)
    age_sec = current_segment_age_seconds(file_path) if file_path is not None else 0
    threshold_sec = stale_segment_after_seconds(row)
    now_ts = time.time()
    progress_age = now_ts - (job.last_media_progress_at or job.started_at or now_ts)
    stalled = progress_age > MEDIA_STALL_SECONDS
    job.stalled_samples = job.stalled_samples + 1 if stalled else 0
    rotation_overdue = file_path is not None and age_sec > threshold_sec
    if not rotation_overdue and job.stalled_samples < MEDIA_STALL_SAMPLES:
        return False

    reason = ERROR_MEDIA_STALLED if stalled else ERROR_STALE_SEGMENT
    rel_path = storage_relative_path(file_path, root=job.archive_root_path) if file_path is not None else None
    event_metadata = {
        "reason": reason,
        "age_seconds": age_sec,
        "stale_after_seconds": threshold_sec,
        "segment_name": file_path.name if file_path is not None else None,
        "progress_age_seconds": round(progress_age),
    }
    log_event(
        "warning",
        "stale_current_segment_detected",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        db_job_id=job.db_job_id,
        relative_path=rel_path,
        age_seconds=age_sec,
        stale_after_seconds=threshold_sec,
    )
    write_audit_event(
        event_type="stale_writing_detected",
        severity="warning",
        message=f"Recorder detected stale writing segment for camera {job.camera_name}",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        metadata=event_metadata,
    )

    job.stale_recovery_count += 1
    job.last_stale_recovery_at = now_ts
    stop_camera(row.id, reason, audit_event="camera_restarted", for_retry=True)
    schedule_retry(job, "Recording media stopped progressing" if stalled else "Recording segment rotation overdue", reason)
    log_event("warning", "stale_current_segment_recovery_attempted", camera_id=job.camera_id, camera_name=job.camera_name, attempt=job.stale_recovery_count)
    return True


def finalize_segments_for_job(job: RecordingJob) -> None:
    if not job.db_job_id:
        return
    reset_segment_directory_watch(job)
    sync_segment_metadata_for_job(job)
    for file_path in discover_job_segments(job):
        create_segment_metadata_if_needed(job, file_path)
        finalize_segment_path(job, file_path)


def enqueue_segment_repair(job: RecordingJob, file_path: Path) -> bool:
    rel_path = storage_relative_path(file_path, root=job.archive_root_path)
    if not rel_path or not job.db_job_id or rel_path not in job.known_segment_paths:
        return False
    try:
        original = file_path.lstat()
    except OSError:
        return False
    # Never let a background completion mutate a reused live camera job.
    snapshot = copy.copy(job)
    snapshot.process = None
    snapshot.segment_baseline_paths = set(job.segment_baseline_paths)
    snapshot.known_segment_paths = {rel_path}
    snapshot.processed_segment_names = set()
    snapshot.segment_discovery_cache = {}
    snapshot.segment_directory_watch = None
    accounting = segment_accounting()

    def publish(candidate, expected, verified):
        return accounting.finalize_segment_path(snapshot, file_path, verified_stat=expected,
                                                replacement_path=candidate, verified_media=verified)

    def failed(reason):
        log_event("warning", "segment_recovery_failed", camera_id=snapshot.camera_id, reason=reason)
        accounting.mark_segment_failed(snapshot, rel_path, reason)

    queued = segment_repairs.submit((job.db_job_id, rel_path), file_path, original, publish, failed)
    if queued:
        remember_processed_segment(job, file_path)
        log_event("info", "segment_recovery_queued", camera_id=job.camera_id)
    return queued


def recover_interrupted_segments(job: RecordingJob) -> None:
    """Finish only this dead writer's pending files, without delaying retries indefinitely."""
    if not job.db_job_id or (job.process is not None and job.process.poll() is None):
        return
    reset_segment_directory_watch(job)
    deadline = time.monotonic() + 6.0
    for file_path in reversed(discover_job_segments(job)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log_event("warning", "segment_recovery_budget_exhausted", camera_id=job.camera_id)
            break
        rel_path = storage_relative_path(file_path, root=job.archive_root_path)
        if not rel_path or rel_path in job.segment_baseline_paths:
            continue
        if segment_repairs.contains(job.db_job_id, rel_path):
            continue
        try:
            create_segment_metadata_if_needed(job, file_path)
            if rel_path not in job.known_segment_paths:
                continue
            verified, reason = inspect_closed_segment(file_path, timeout=min(3.0, remaining))
            if verified is not None and finalize_segment_path(job, file_path, verified_stat=verified.stat, verified_media=verified):
                continue
            if reason in {"segment_recovery_missing_duration", "segment_recovery_missing_seek_index",
                          "segment_recovery_probe_failed"} and enqueue_segment_repair(job, file_path):
                continue
            log_event("warning", "segment_recovery_unconfirmed", camera_id=job.camera_id,
                      reason=reason if verified is None else "segment_recovery_finalization_refused")
        except Exception as exc:
            log_event("warning", "segment_recovery_failed", camera_id=job.camera_id, error=redact_text(str(exc)))


def mark_segments_failed_for_job(job: RecordingJob, error: str) -> None:
    if not job.db_job_id:
        return
    sync_segment_metadata_for_job(job)
    with engine.begin() as conn:
        result = conn.execute(
            text(
                """
                UPDATE recording_segments
                SET status = :status,
                    error_message = :error_message,
                    integrity_status = :integrity_status,
                    integrity_error = :error_message,
                    last_integrity_check_at = timezone('UTC', NOW()),
                    reconciliation_status = :reconciliation_status,
                    reconciliation_checked_at = timezone('UTC', NOW()),
                    updated_at = timezone('UTC', NOW())
                WHERE job_id = :job_id
                  AND ownership = :ownership
                  AND source = :source
                  AND status = :writing
                  AND NOT (relative_path = ANY(CAST(:recovering_paths AS TEXT[])))
                """
            ),
            {
                "job_id": job.db_job_id,
                "ownership": OWNERSHIP_KM_VMS,
                "source": METADATA_SOURCE_RECORDER,
                "writing": SEGMENT_STATUS_WRITING,
                "recovering_paths": segment_repairs.paths(job.db_job_id),
                "status": SEGMENT_STATUS_FAILED,
                "error_message": truncate_error(redact_text(error)),
                "integrity_status": "partial_file",
                "reconciliation_status": "partial_file",
            },
        )
    if result.rowcount <= 0:
        return
    log_event("warning", "segment_failed", camera_id=job.camera_id, camera_name=job.camera_name, db_job_id=job.db_job_id, error=error)
    write_audit_event(
        event_type="segment_summary",
        severity="warning",
        message=f"Recorder marked failed segments for camera {job.camera_name}",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        metadata={"job_id": job.db_job_id, "failed_count": int(result.rowcount), "error_type": classify_error(error)},
    )


def mark_stale_writing_segments_on_startup() -> None:
    try:
        with engine.begin() as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE recording_segments
                    SET status = :stale_status,
                        error_message = COALESCE(error_message, :error_message),
                        integrity_status = :integrity_status,
                        integrity_error = COALESCE(integrity_error, :error_message),
                        last_integrity_check_at = NOW(),
                        cleanup_candidate = FALSE,
                        reconciliation_status = :reconciliation_status,
                        reconciliation_checked_at = NOW(),
                        updated_at = NOW()
                    WHERE ownership = :ownership
                      AND source = :source
                      AND status = :writing
                      AND job_id IN (
                          SELECT id FROM recording_jobs
                          WHERE recorder_instance_id IS DISTINCT FROM :instance_id
                      )
                    """
                ),
                {
                    "stale_status": SEGMENT_STATUS_STALE_WRITING,
                    "error_message": "recorder restarted with stale writing segment",
                    "integrity_status": "stale_writing_segment",
                    "reconciliation_status": "stale_writing_segment",
                    "ownership": OWNERSHIP_KM_VMS,
                    "source": METADATA_SOURCE_RECORDER,
                    "writing": SEGMENT_STATUS_WRITING,
                    "instance_id": RECORDER_INSTANCE_ID,
                },
            )
        if result.rowcount:
            log_event("warning", "stale_writing_segments_marked", count=result.rowcount)
            write_audit_event(
                event_type="stale_writing_detected",
                severity="warning",
                message="Recorder detected stale writing segments on startup",
                metadata={"stale_writing_count": int(result.rowcount)},
            )
    except Exception as exc:
        log_event("warning", "stale_writing_reconciliation_failed", error=str(exc))


def reconcile_previous_recorder_instances() -> None:
    with engine.begin() as conn:
        result = conn.execute(text("""
            UPDATE recording_jobs
            SET state = 'stopped',
                stop_reason = 'previous_recorder_instance_interrupted',
                ffmpeg_pid = NULL,
                updated_at = timezone('UTC', NOW())
            WHERE recorder_instance_id IS DISTINCT FROM :instance_id
              AND ownership = :ownership AND source = :source
              AND state IN ('starting', 'recording', 'stopping', 'restarting')
        """), {"instance_id": RECORDER_INSTANCE_ID, "ownership": OWNERSHIP_KM_VMS, "source": METADATA_SOURCE_RECORDER})
        conn.execute(text("""
            UPDATE recorder_runtime_status SET loop_state = 'replaced'
            WHERE recorder_instance_id IS DISTINCT FROM :instance_id
              AND loop_state NOT IN ('shutdown', 'replaced')
        """), {"instance_id": RECORDER_INSTANCE_ID})
    if result.rowcount:
        log_event("info", "previous_recorder_jobs_interrupted", count=result.rowcount)


def choose_input_url(row) -> str | None:
    preferred = (getattr(row, "default_record_stream", None) or DEFAULT_RECORD_STREAM).lower()
    protocol = (row.protocol or "").lower()
    if event_policy(row) or link_configured(row):
        # An event writer uses the user's logical recording stream, which may
        # be a camera's Sub profile. Never substitute another stream silently.
        allowed = ("rtsp", "onvif") if link_configured(row) or ai_policy(row) else ("onvif",)
        return (row.rtsp_sub_url if preferred == "sub" else row.rtsp_main_url) if protocol in allowed else None
    if preferred == "sub":
        primary = row.rtsp_sub_url or row.rtsp_main_url
    else:
        primary = row.rtsp_main_url or row.rtsp_sub_url

    if protocol in {"rtsp", "onvif"}:
        return primary
    return None


def camera_signature(row, recording_format: str) -> tuple[Any, ...]:
    return (
        row.name,
        row.storage_folder_name,
        bool(row.enabled),
        row.protocol,
        row.rtsp_main_url,
        row.rtsp_sub_url,
        row.rtsp_transport,
        row.recording_mode,
        row.default_record_stream,
        int(row.segment_minutes or 5),
        getattr(row, "analysis_timezone", None) or "UTC",
        getattr(row, "recording_archive_root_id", None),
        normalize_recording_format(recording_format),
    )


def ffmpeg_cmd(camera, job: RecordingJob) -> tuple[list[str], str] | tuple[None, None]:
    input_url = choose_input_url(camera)
    if not input_url:
        return None, None

    segment_minutes = int(camera.segment_minutes or 5)
    segment_seconds = max(segment_minutes, 1) * 60
    if not job.db_job_id:
        raise RuntimeError("recording job metadata is required before building segment path")
    recording_format = normalize_recording_format(job.recording_format)
    media_metadata = format_metadata(recording_format)
    root_id, root_path = writer_archive_root(camera, job)
    if not root_path.exists() or not root_path.is_dir():
        raise RuntimeError("active_archive_root_unavailable")
    namespace_root = root_path / STORAGE_NAMESPACE
    if root_path != STORAGE_ROOT:
        problem = secondary_write_state(root_path, STORAGE_NAMESPACE, was_full=root_id in secondary_low_disk_roots)
        if problem:
            raise OSError(problem)
    namespace_root.mkdir(parents=True, exist_ok=True)
    if not os.access(namespace_root, os.W_OK):
        raise PermissionError("active_archive_root_unwritable")
    job.archive_root_id = root_id
    job.archive_root_path = root_path
    zone = recording_zone(getattr(camera, "analysis_timezone", None))
    segment_pattern = build_segment_pattern(camera.id, camera.name, job.db_job_id, recording_format, root=root_path, zone=zone)

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel", FFMPEG_LOGLEVEL,
        "-rtsp_transport", (camera.rtsp_transport or "tcp"),
        *(["-timeout", "15000000"] if input_url.lower().startswith(("rtsp://", "rtsps://")) else []),
        "-i", input_url,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-c:v", "copy",
        "-c:a", "aac",
        "-f", "segment",
        "-segment_time", str(segment_seconds),
        "-reset_timestamps", "1",
        "-strftime", "1",
        "-segment_format", media_metadata["segment_format"],
    ]
    if recording_format == "mp4":
        cmd.extend(["-movflags", "+faststart"])
    cmd.append(segment_pattern)
    return cmd, segment_pattern


def mark_camera_status(camera_id: int, status: str, last_error: str | None = None) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE cameras
                SET status = :status,
                    last_error = :last_error,
                    updated_at = NOW()
                WHERE id = :camera_id
                  AND (
                      status IS DISTINCT FROM :status
                      OR last_error IS DISTINCT FROM :last_error
                  )
                """
            ),
            {
                "camera_id": camera_id,
                "status": status,
                "last_error": truncate_error(redact_text(last_error)) if last_error else None,
            },
        )


def external_camera_status(state: str) -> str:
    if state == RecorderState.DISABLED:
        return "disabled"
    if state in {RecorderState.ERROR, RecorderState.RESTARTING}:
        return "error"
    if state == RecorderState.RECORDING:
        return "starting"
    if state == RecorderState.IDLE:
        return "idle"
    return "stopped"


def update_camera_status_from_job(job: RecordingJob) -> None:
    status = "recording" if job.state == RecorderState.RECORDING and job.known_segment_paths else external_camera_status(job.state)
    mark_camera_status(job.camera_id, status, job.last_error)


def get_or_create_job(row) -> RecordingJob:
    job = jobs.get(row.id)
    if job is None:
        job = RecordingJob(
            camera_id=row.id,
            camera_name=row.name,
            folder_name=row.storage_folder_name,
            recording_mode=row.recording_mode,
            enabled=bool(row.enabled),
            config_signature=camera_signature(row, DEFAULT_RECORDING_FORMAT),
        )
        jobs[row.id] = job
    else:
        job.camera_name = row.name
        job.folder_name = row.storage_folder_name
        job.recording_mode = row.recording_mode
        job.enabled = bool(row.enabled)
    return job


def read_stream_tail(job: RecordingJob) -> None:
    stream = job.process.stderr if job.process else None
    if stream is None:
        return
    try:
        for line in stream:
            line = redact_text(line.rstrip())
            if line:
                job.stderr_tail.append(line)
    except Exception as exc:
        job.stderr_tail.append(f"stderr reader failed: {redact_text(str(exc))}")


def start_stderr_reader(job: RecordingJob) -> None:
    thread = threading.Thread(target=read_stream_tail, args=(job,), name=f"recorder-stderr-{job.camera_id}", daemon=True)
    job.stderr_thread = thread
    thread.start()


def stderr_tail_text(job: RecordingJob) -> str:
    return truncate_error("\n".join(job.stderr_tail))


def classify_error(message: str | None, exit_code: int | None = None) -> str:
    text_value = (message or "").lower()
    if "no such file or directory" in text_value and "ffmpeg" in text_value:
        return ERROR_FFMPEG_NOT_FOUND
    if any(value in text_value for value in ("unauthorized", "forbidden", "authentication failed")) or re.search(
        r"(?:server returned|(?:http|rtsp)(?:/\d(?:\.\d)?)?|failed:?)\s+(?:401|403)\b", text_value
    ):
        return ERROR_AUTH_FAILED
    if any(value in text_value for value in ("connection", "timed out", "timeout", "no route to host", "network is unreachable", "end of file")):
        return ERROR_NETWORK_TIMEOUT
    if "permission denied" in text_value:
        return ERROR_PERMISSION_DENIED
    if "storage" in text_value or "read-only file system" in text_value or "no space left" in text_value:
        return ERROR_STORAGE_UNAVAILABLE
    if "mount" in text_value or "not a directory" in text_value or "directory nonexistent" in text_value:
        return ERROR_STORAGE_UNAVAILABLE
    if "no such file" in text_value or "invalid data" in text_value or "invalid argument" in text_value:
        return ERROR_INVALID_RTSP
    if exit_code is not None:
        return ERROR_PROCESS_CRASHED
    return ERROR_UNKNOWN_FFMPEG


def classify_preflight_error(exc: Exception) -> str:
    if isinstance(exc, PermissionError):
        return ERROR_PERMISSION_DENIED
    if isinstance(exc, OSError) and exc.errno in {errno.EROFS, errno.ENOSPC, errno.ENOENT, errno.ENOTDIR}:
        return ERROR_STORAGE_UNAVAILABLE
    return classify_error(str(exc))


def schedule_retry(job: RecordingJob, error: str, error_type: str, exit_code: int | None = None) -> None:
    job.last_exit_code = exit_code
    job.restart_count += 1
    job.retry_count += 1
    job.last_retry_at = time.time()
    backoff = BACKOFF_STEPS_SECONDS[min(job.retry_count - 1, len(BACKOFF_STEPS_SECONDS) - 1)]
    if error_type in {ERROR_AUTH_FAILED, ERROR_INVALID_RTSP, ERROR_FFMPEG_NOT_FOUND, ERROR_PERMISSION_DENIED, ERROR_STORAGE_UNAVAILABLE}:
        backoff = BLOCKED_RETRY_SECONDS
    job.next_retry_at = time.time() + backoff
    job.stable_progress_since = None
    job.set_state(RecorderState.RESTARTING, error=error, error_type=error_type)
    update_camera_status_from_job(job)
    update_recording_job(job, state=RecorderState.RESTARTING, last_error=error, last_error_type=error_type, last_exit_code=exit_code)
    log_event(
        "warning",
        "retry_scheduled",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        error_type=error_type,
        exit_code=exit_code,
        retry_count=job.retry_count,
        next_retry_at=iso_ts(job.next_retry_at),
    )
    write_audit_event(
        event_type="backoff_entered",
        severity="warning",
        message=f"Recorder scheduled retry for camera {job.camera_name}: {error_type}",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        metadata={
            "error_type": error_type,
            "exit_code": exit_code,
            "retry_count": job.retry_count,
            "backoff_seconds": backoff,
            "next_retry_at": iso_ts(job.next_retry_at),
        },
    )


def can_retry(job: RecordingJob) -> bool:
    return bool(job.next_retry_at and job.next_retry_at <= time.time())


def apply_archive_route(job: RecordingJob, route) -> None:
    previous = job.storage_route.target if job.storage_route else None
    target = route.target
    if (job.state == RecorderState.RESTARTING and target and target.ready
            and (not previous or previous.root_id != target.root_id)
            and job.last_error_type in {ERROR_STORAGE_UNAVAILABLE, ERROR_PERMISSION_DENIED}):
        # None disarms retries. Only waive the old volume's backoff on a new ready route.
        job.next_retry_at = time.time()
    job.storage_route = route


def handle_start_failure(
    job: RecordingJob,
    *,
    event: str,
    error: str,
    error_type: str,
    exit_code: int | None = None,
) -> None:
    job.process = None
    job.photo_relay = None
    job.pid = None
    update_recording_job(job, state=RecorderState.RESTARTING, last_error=error, last_error_type=error_type, last_exit_code=exit_code)
    log_event(
        "error",
        event,
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        error_type=error_type,
        error=error,
    )
    write_audit_event(
        event_type="ffmpeg_start_failed",
        severity="error",
        message=f"Recorder failed to start FFmpeg for camera {job.camera_name}: {error_type}",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        metadata={"error_type": error_type, "exit_code": exit_code},
    )
    schedule_retry(job, error, error_type, exit_code=exit_code)


def handle_retention_failure(job: RecordingJob, exc: Exception) -> None:
    error = redact_text(str(exc))
    error_type = classify_preflight_error(exc)
    log_event(
        "error",
        "retention_storage_precheck_failed",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        error_type=error_type,
        error=error,
    )
    update_recording_job(job, state=RecorderState.RESTARTING, last_error=error, last_error_type=error_type)
    schedule_retry(job, error, error_type)


def event_start_allowed(row, job: RecordingJob, policy: dict) -> bool:
    # The outer poll can spend time finalizing other cameras. Recheck explicit
    # pause, source selection and disk authority before opening a new event writer.
    request = job.event_decision.request if job.event_decision else None
    group = job.group_window
    if group is not None and not group.active(time.monotonic()):
        return False
    if request is None or (request == "event" and time.monotonic() >= job.event_episode.deadline):
        return False
    with engine.connect() as conn:
        return conn.execute(text("""
            SELECT c.id
              FROM cameras c
              CROSS JOIN (
                  SELECT recording_suspended_by_low_disk, event_recording_emergency_enabled, archive_failover_enabled, group_recording
                    FROM system_settings ORDER BY id LIMIT 1
              ) flags
             WHERE c.id = :camera_id AND c.enabled AND c.deleted_at IS NULL
               AND c.status <> 'deleting'
               AND ((CAST(:group_revision AS text) IS NOT NULL
                     AND flags.group_recording ->> 'enabled' = 'true'
                     AND flags.group_recording ->> 'revision' = :group_revision
                     AND c.recording_policy ->> 'mode' IN ('events','linked'))
                    OR (CAST(:group_revision AS text) IS NULL AND (:source = 'ai' OR c.protocol = 'onvif')))
               AND c.recording_policy ->> 'source' = :source
               AND c.recording_policy ->> 'revision' = :revision
               AND (c.recording_signal_state ->> 'recording_cutoff_at') IS NOT DISTINCT FROM :cutoff
               AND c.default_record_stream IS NOT DISTINCT FROM :record_stream
               AND c.default_live_stream IS NOT DISTINCT FROM :live_stream
               AND c.rtsp_transport IS NOT DISTINCT FROM :transport
               AND c.rtsp_main_url IS NOT DISTINCT FROM :main_url
               AND c.rtsp_sub_url IS NOT DISTINCT FROM :sub_url
               AND c.recording_archive_root_id IS NOT DISTINCT FROM :recording_root
               AND (:routed OR NOT flags.recording_suspended_by_low_disk OR EXISTS (
                   SELECT 1 FROM archive_roots a WHERE a.id = c.recording_archive_root_id
                   AND NOT a.is_active AND a.retired_at IS NULL))
               AND (NOT :fallback OR COALESCE(flags.archive_failover_enabled, FALSE))
               AND (:normal_event OR flags.event_recording_emergency_enabled)
            """), {
                "camera_id": row.id, "revision": str(policy["revision"]),
                "cutoff": recording_cutoff(row) if group is not None else job.event_episode.cutoff,
                "group_revision": str(group.settings.revision) if group is not None else None,
                "record_stream": row.default_record_stream, "main_url": row.rtsp_main_url, "sub_url": row.rtsp_sub_url,
                "live_stream": row.default_live_stream, "transport": row.rtsp_transport,
                "recording_root": getattr(row, "recording_archive_root_id", None),
                "routed": bool(job.storage_route and job.storage_route.target),
                "fallback": bool(job.storage_route and job.storage_route.fallback),
                "normal_event": request != "emergency", "source": policy["source"],
            }).first() is not None


def linked_start_allowed(row, job: RecordingJob) -> bool:
    # The poll can spend time closing a different camera. Re-read the graph
    # and disk/receiver authority before opening any new dependent writer.
    intent = job.link_intent
    if intent is None or not intent.allows_start(time.monotonic()):
        return False
    with engine.connect() as conn:
        current_rows = camera_control_rows(conn)
    current = next((value for value in current_rows if value.id == row.id), None)
    route_snapshot = archive_destinations() if job.storage_route else None
    available = (bool(archive_route_for(current, job, route_snapshot, time.monotonic()).target)
                 if current is not None and route_snapshot else
                 current is not None and not write_target_problem(current, current.event_low_disk is not False))
    if (not camera_present(current) or not current.enabled or not available
            or current.default_live_stream != row.default_live_stream
            or camera_signature(current, job.recording_format) != camera_signature(row, job.recording_format)):
        return False
    _, links = camera_control_intents(current_rows, low_disk=False, fresh=True, archive_snapshot=route_snapshot)
    existing = links.get(row.id)
    return bool(existing and existing.generation == intent.generation
                and existing.decision.request == intent.decision.request
                and existing.allows_start(time.monotonic()))


def scheduled_start_allowed(row, job, policy):
    # The current poll can run through a minute boundary or a concurrent
    # camera edit. Re-check real time and actual configuration before launch.
    with engine.connect() as conn:
        rows = camera_control_rows(conn, camera_id=row.id)
    current = rows[0] if rows else None
    if not camera_present(current) or not current.enabled or schedule_policy(current) != policy:
        return False
    if (current.default_live_stream != row.default_live_stream
            or camera_signature(current, job.recording_format) != camera_signature(row, job.recording_format)):
        return False
    if schedule_decision(current, policy, time.time()).request != "continuous":
        return False
    if job.storage_route is not None:
        target = archive_route_for(current, job, archive_destinations(), time.monotonic()).target
        return bool(target and job.storage_route.target and target.root_id == job.storage_route.target.root_id)
    return not write_target_problem(current, current.event_low_disk is not False)


def start_camera(row) -> None:
    job = get_or_create_job(row)
    proc = job.process
    if proc and proc.poll() is None:
        job.set_state(RecorderState.RECORDING)
        update_camera_status_from_job(job)
        update_recording_job(
            job,
            state=RecorderState.RECORDING,
            ffmpeg_pid=job.pid,
            last_error=None,
            last_error_type=None,
            last_exit_code=None,
        )
        log_event("warning", "duplicate_process_prevented", camera_id=job.camera_id, camera_name=job.camera_name, pid=job.pid)
        write_audit_event(
            event_type="duplicate_process_prevented",
            severity="warning",
            message=f"Recorder prevented duplicate FFmpeg process for camera {job.camera_name}",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"pid": job.pid},
        )
        return

    try:
        admitted = recording_start_allowed(engine)
        policy = (linked_policy(row) or event_policy(row)) if job.group_window is not None else event_policy(row)
        if admitted and policy is not None:
            admitted = event_start_allowed(row, job, policy)
        schedule = schedule_policy(row)
        if admitted and schedule is not None and not scheduled_start_allowed(row, job, schedule):
            job.waiting_for_storage_activation = False
            return
        if admitted and job.group_window is None and link_configured(row) and not linked_start_allowed(row, job):
            job.waiting_for_storage_activation = False
            return
    except Exception as exc:
        # Unknown binding/admission is not permission to start a new writer.
        admitted = False
        if not job.waiting_for_storage_activation:
            log_event("warning", "storage_start_admission_unavailable", error=redact_text(str(exc)))
    if not admitted:
        if not job.waiting_for_storage_activation:
            log_event("info", "recording_waits_for_storage_activation", camera_id=job.camera_id)
        job.waiting_for_storage_activation = True
        job.set_state(RecorderState.IDLE)
        update_camera_status_from_job(job)
        return
    job.waiting_for_storage_activation = False

    if job.db_job_id and job.stopped_at is None:
        close_recording_job(job, state=RecorderState.STOPPED, reason="retry_replaced", error=job.last_error)
    job.stopped_at = None
    job.last_media_progress_at = None
    job.stable_progress_since = None
    job.current_media_relative_path = None
    job.current_media_size = 0
    job.stalled_samples = 0
    try:
        create_recording_job(row, job)
    except Exception as exc:
        log_event("warning", "metadata_write_failed", camera_id=job.camera_id, camera_name=job.camera_name, error=str(exc))
        try:
            schedule_retry(job, "Recording job metadata could not be committed", ERROR_PROCESS_START_FAILED)
        except Exception as retry_exc:
            # Backoff/state were set before persistence. The same pending id is
            # reconciled on the next attempt even while the DB remains offline.
            log_event("warning", "metadata_retry_persistence_failed", camera_id=job.camera_id, error=str(retry_exc))
        return

    try:
        cmd, output_pattern = ffmpeg_cmd(row, job)
    except Exception as exc:
        error = redact_text(str(exc))
        handle_start_failure(
            job,
            event="recording_preflight_failed",
            error=error,
            error_type=classify_preflight_error(exc),
        )
        return

    if not cmd:
        error = "recording input URL is not configured"
        handle_start_failure(
            job,
            event="invalid_input_or_rtsp_error",
            error=error,
            error_type=ERROR_INVALID_RTSP,
        )
        return

    job.set_state(RecorderState.STARTING)
    job.current_output_path = output_pattern
    job.segment_baseline_paths = capture_segment_baseline(output_pattern, job.camera_id, job.camera_name, root=job.archive_root_path)
    job.known_segment_paths.clear()
    reset_segment_directory_watch(job)
    job.segment_discovery_cache.clear()
    job.processed_segment_names.clear()
    job.config_signature = camera_signature(row, job.recording_format)
    update_camera_status_from_job(job)
    trigger = None
    if (job.group_window is None and job.link_intent is None and job.event_decision
            and job.event_decision.request == "event" and policy is not None and job.event_episode.episode_started_at):
        trigger = (job.event_episode.episode_started_at, policy["source"])
    update_recording_job(
        job,
        state=RecorderState.STARTING,
        last_error=None,
        last_error_type=None,
        last_exit_code=None,
    )

    relay = None
    try:
        zone = recording_zone(getattr(row, "analysis_timezone", None))
        if job.event_buffer is not None:
            started_at = (job.group_window.started_at if job.group_window else
                          job.link_intent.started_at if job.link_intent else job.event_episode.episode_started_at)
            proc = BufferedWriter(job.event_buffer, output_pattern, segment_duration_seconds_for_row(row),
                                  started_at or time.time(), zone=zone)
        else:
            if AI_EVENT_ROOT:
                role = selected_source_stream(row)
                configured = row.rtsp_sub_url if role == "sub" else row.rtsp_main_url
                input_url = choose_input_url(row)
                if configured != input_url:
                    # The normal recorder can fall back to the other profile.
                    # Advertise its actual name, not the unavailable preference.
                    role = "main" if role == "sub" else "sub"
                    configured = row.rtsp_sub_url if role == "sub" else row.rtsp_main_url
                if configured and configured == input_url:
                    relay = RecorderRelay.open(AI_EVENT_ROOT, row.id, role, input_url, row.rtsp_transport or "tcp",
                                               still=bool(getattr(row, "events_enabled", False)))
            try:
                media_args, media_env = media_command(relay.args(cmd) if relay else cmd, read_paths=local_media_inputs(cmd),
                                                      output_dir=Path(output_pattern).parent, timestamp_zone=zone.key)
                proc = subprocess.Popen(
                    media_args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    env=media_env,
                    close_fds=True,
                    text=True,
                    bufsize=1,
                    **(relay.popen_options() if relay else {}),
                )
            finally:
                if relay:
                    relay.done_spawning()
    except FileNotFoundError as exc:
        error = redact_text(str(exc))
        handle_start_failure(
            job,
            event="ffmpeg_start_failed",
            error=error,
            error_type=ERROR_FFMPEG_NOT_FOUND,
        )
        return
    except Exception as exc:
        error = redact_text(str(exc))
        error_type = classify_error(error)
        if error_type == ERROR_UNKNOWN_FFMPEG:
            error_type = ERROR_PROCESS_START_FAILED
        handle_start_failure(
            job,
            event="ffmpeg_start_failed",
            error=error,
            error_type=error_type,
        )
        return

    job.process = proc
    job.photo_relay = relay
    job.pid = proc.pid
    job.started_at = time.time()
    group = job.group_window
    job.group_writer_episode = group.episode_key if group else None
    job.group_writer_triggers.clear()
    group_triggers = group.writer_triggers(row, episode_key=job.group_writer_episode,
                                           writer_started=job.started_at) if group else ()
    job.stopped_at = None
    job.last_exit_code = None
    job.stderr_tail.clear()
    job.set_state(RecorderState.STARTING)
    start_stderr_reader(job)
    update_camera_status_from_job(job)
    update_recording_job(
        job,
        state=RecorderState.STARTING,
        ffmpeg_pid=job.pid,
        last_error=None,
        last_error_type=None,
        last_exit_code=None,
        started_trigger=trigger,
        group_triggers=group_triggers,
    )
    job.group_writer_triggers.update(group_triggers)
    log_event("info", "recording_started", camera_id=job.camera_id, camera_name=job.camera_name, pid=job.pid, output_pattern=job.current_output_path, recording_format=job.recording_format)
    if trigger is None:
        write_audit_event(
            event_type="camera_started",
            message=f"Recorder started recording camera {job.camera_name}",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"pid": job.pid, "state": job.state, "recording_format": job.recording_format},
        )


def stop_camera(camera_id: int, reason: str = "stopped", audit_event: str = "recording_stopped", *, for_retry: bool = False, graceful_format_change: bool = False, stop_requested: bool = False) -> bool:
    job = jobs.get(camera_id)
    if not job:
        return True

    proc = job.process
    previous_state = job.state
    job.set_state(RecorderState.STOPPING)
    if reason != "shutdown":
        update_camera_status_from_job(job)
        if job.event_decision is not None and job.db_job_id:
            update_recording_job(job, state=RecorderState.STOPPING, stop_reason=reason)
    forced_stop = False

    if proc and proc.poll() is None:
        if not stop_requested:
            proc.terminate()
        try:
            proc.wait(timeout=STOP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            if graceful_format_change:
                # Never force-kill a writer merely to apply a format preference.
                job.set_state(previous_state)
                update_camera_status_from_job(job)
                update_recording_job(job, state=previous_state, stop_reason="recording_format_finish_timeout")
                job.format_change_retry_at = time.monotonic() + 30
                log_event("warning", "recording_format_finish_timeout", camera_id=job.camera_id)
                return False
            proc.kill()
            proc.wait(timeout=5)
            forced_stop = True

    if proc:
        job.last_exit_code = proc.poll()

    if job.stderr_thread and job.stderr_thread.is_alive():
        job.stderr_thread.join(timeout=1)

    finalized = True
    try:
        if forced_stop:
            recover_interrupted_segments(job)
            mark_segments_failed_for_job(job, "recording writer required forced termination")
        else:
            finalize_segments_for_job(job)
        if graceful_format_change and job.db_job_id:
            with engine.begin() as conn:
                unfinished = conn.execute(text(
                    "SELECT COUNT(*) FROM recording_segments WHERE job_id = :job_id "
                    "AND status IN ('writing', 'failed', 'stale_writing')"
                ), {"job_id": job.db_job_id}).scalar_one()
            finalized = unfinished == 0
    except Exception as exc:
        if reason == "shutdown":
            # The closed file can still be reconciled on the next startup.
            log_event("warning", "shutdown_finalization_failed", camera_id=job.camera_id, error_type=type(exc).__name__)
        elif not graceful_format_change:
            raise
        finalized = False
    if graceful_format_change and not finalized:
        reason = "recording_format_finalization_failed"

    job.process = None
    job.photo_relay = None
    job.pid = None
    job.stopped_at = time.time()
    job.next_retry_at = None
    if reason == RecorderState.DISABLED:
        job.set_state(RecorderState.DISABLED)
    elif reason in {RecorderState.IDLE, "event_recording_waiting", "linked_recording_waiting", "schedule_waiting",
                   "critical_low_disk_recording_suspended"}:
        job.set_state(RecorderState.IDLE)
    else:
        job.set_state(RecorderState.STOPPED)
    update_camera_status_from_job(job)
    if for_retry:
        update_recording_job(job, state=RecorderState.RESTARTING, ffmpeg_pid=None, stop_reason=reason)
    else:
        close_recording_job(job, state=job.state, reason=reason)
    job.last_media_progress_at = None
    job.stable_progress_since = None
    job.stalled_samples = 0
    job.format_change_target = None
    job.format_change_anchor = None
    job.format_change_requested_epoch = None
    job.format_change_retry_at = 0
    if job.event_buffer is not None:
        job.event_buffer.idle()
    log_event("info", "recording_stopped", camera_id=job.camera_id, camera_name=job.camera_name, reason=reason, exit_code=job.last_exit_code)
    write_audit_event(
        event_type="camera_stopped" if audit_event == "recording_stopped" else audit_event,
        message=f"Recorder stopped recording camera {job.camera_name}: {reason}",
        camera_id=job.camera_id,
        camera_name=job.camera_name,
        metadata={"reason": reason, "exit_code": job.last_exit_code},
    )
    return finalized


def enforce_retention(camera_id: int, folder_name: str, retention_days: int, storage_quota_gb: int, *, target_root=None) -> None:
    root = kmvms_recordings_root(target_root) / f"camera_{int(camera_id)}"
    root.parent.mkdir(parents=True, exist_ok=True)
    if not root.exists():
        return
    if not root.is_dir():
        raise NotADirectoryError(str(root))
    root.stat()


def retention_ready(row, job: RecordingJob) -> bool:
    try:
        target = (writer_archive_root(row, job)[1]
                  if (job.storage_route is not None or getattr(row, "recording_archive_root_id", None)) and job.process is None
                  else None)
        enforce_retention(
            row.id,
            row.storage_folder_name,
            int(row.retention_days or 30),
            int(row.storage_quota_gb or 50),
            **({"target_root": target} if target is not None else
               {"target_root": job.archive_root_path} if job.process is not None and job.archive_root_path != STORAGE_ROOT else {}),
        )
    except Exception as exc:
        handle_retention_failure(job, exc)
        return False
    return True


def idle_camera(row, job: RecordingJob, state: str, reason: str, *, audit_event: str = "recording_stopped") -> None:
    job.retry_count = 0
    job.stale_recovery_count = 0
    job.next_retry_at = None
    job.waiting_for_storage_activation = False
    if job.process is not None:
        stop_camera(job.camera_id, reason, audit_event=audit_event)
    else:
        changed = job.state != state
        job.set_state(state)
        if changed or getattr(row, "status", None) != external_camera_status(state):
            update_camera_status_from_job(job)
        if job.db_job_id or job.pending_db_job_id:
            close_recording_job(job, state=state, reason=reason)


def reconcile_event_buffer(row, job, policy, *, allowed, suspended=False, enabled=True):
    signature = None
    link = job.link_intent
    if allowed and policy:
        preview_role = "main" if row.default_live_stream == "main" else "sub"
        preview_url = row.rtsp_main_url if preview_role == "main" else row.rtsp_sub_url
        # A continuously recording source has no pre-event interval. Use a
        # single on-demand writer for the assigned stream, with no second feed.
        continuous = link is not None and link.mode == "continuous"
        ai_continuous = job.ai_generation is not None and policy["mode"] in {"continuous", "scheduled"}
        signature = (choose_input_url(row), selected_source_stream(row), preview_url, preview_role,
                     row.rtsp_transport or "tcp", "economical" if continuous else "full_quality" if ai_continuous else policy["profile"],
                     0 if continuous or ai_continuous else policy.get("prebuffer_seconds", 0),
                     policy["revision"], link.generation if link is not None else job.ai_generation or recording_cutoff(row),
                     job.group_window.settings.revision if job.group_window is not None else None)
    if signature != job.event_buffer_signature:
        if job.process is not None:
            if link is None:
                reason = "event_recording_configuration_changed" if allowed else "event_recording_suspended"
            elif not enabled:
                reason = RecorderState.DISABLED
            elif suspended:
                reason = "critical_low_disk_recording_suspended"
            elif allowed:
                reason = "linked_recording_configuration_changed"
            else:
                reason = "linked_recording_waiting"
            stop_camera(row.id, reason)
        if job.event_buffer is not None:
            job.event_buffer.close()
            job.event_buffer = None
        job.event_buffer_signature = signature
        if signature is not None:
            hooks = {}
            if job.ai_generation:
                camera, generation = row.id, job.ai_generation
                hooks = {"analysis": lambda stream, packet: local_ai.offer(camera, generation, stream, packet),
                         "analysis_switch": lambda stream: local_ai.select_stream(camera, generation, stream)}
            job.event_buffer = BufferedCamera(event_buffer_budget, row.id, *signature[:7],
                                             still=bool(getattr(row, "events_enabled", False) or job.ai_generation), **hooks)
    if job.event_buffer is not None:
        job.event_buffer.set_still(bool(getattr(row, "events_enabled", False) or job.ai_generation))
        if job.ai_generation:
            job.event_buffer.prime(job.process if isinstance(job.process, BufferedWriter) else None)
        else:
            job.event_buffer.prime()
        if job.process is None:
            job.event_buffer.idle()


def sync_camera_writer(row, job, format_choice, low_disk, *, enabled, storage_problem=None, progress_checked=None):
    if not enabled:
        idle_camera(row, job, RecorderState.DISABLED, RecorderState.DISABLED, audit_event="camera_disabled_recording_stopped")
        return
    if low_disk and (row.recording_mode == "always" or job.event_decision is not None):
        reason = storage_problem or "critical_low_disk_recording_suspended"
        idle_camera(row, job, RecorderState.IDLE, reason, audit_event=reason)
        if storage_problem and (storage_problem != job.archive_target_problem or job.last_error != storage_problem):
            job.archive_target_problem = storage_problem
            job.last_error = storage_problem
            update_camera_status_from_job(job)
        return
    if job.archive_target_problem:
        job.archive_target_problem = None
        job.last_error = None
        update_camera_status_from_job(job)
    if job.event_decision is not None:
        if job.event_decision.request is None:
            reason = ("linked_recording_waiting" if job.link_intent is not None else
                      "schedule_waiting" if schedule_policy(row) is not None else "event_recording_waiting")
            idle_camera(row, job, RecorderState.IDLE, reason)
            return
    elif row.recording_mode != "always":
        idle_camera(row, job, RecorderState.IDLE, RecorderState.IDLE)
        return

    if job.state == RecorderState.RESTARTING and not can_retry(job):
        return
    if not retention_ready(row, job):
        return

    effective_recording_format, format_apply_mode, format_requested_epoch = format_choice
    desired_signature = camera_signature(row, effective_recording_format)
    route_target = job.storage_route.target.root_id if job.storage_route and job.storage_route.target else None
    following_route = bool(route_target and job.archive_root_id and route_target != job.archive_root_id)
    if job.process and job.process.poll() is None and not (following_route and job.storage_writer_unavailable):
        if (relay := getattr(job, "photo_relay", None)) is not None:
            relay.set_still(bool(getattr(row, "events_enabled", False)))
        if not progress_checked:
            sync_segment_metadata_for_job(job)
        else:
            sync_segment_metadata_for_job(job, progress_checked=progress_checked)
        if handle_stale_current_segment(row, job):
            return

    if job.config_signature and (job.config_signature != desired_signature or following_route) and job.process and job.process.poll() is None:
        format_changed = job.recording_format != effective_recording_format
        format_only = format_changed and job.config_signature[:-1] == desired_signature[:-1]
        root_changed = following_route or job.config_signature[-2] != desired_signature[-2]
        root_only = root_changed and job.config_signature[:-2] == desired_signature[:-2] and not format_changed
        zone_only = (
            not root_changed and not format_changed
            and job.config_signature[:-3] == desired_signature[:-3]
            and job.config_signature[-3] != desired_signature[-3]
        )
        if (format_only or root_only or zone_only) and not (following_route and job.storage_writer_unavailable):
            if time.monotonic() < job.format_change_retry_at:
                return
            change_key = (f"root:{route_target or desired_signature[-2]}" if root_only else
                          f"zone:{desired_signature[-3]}" if zone_only else effective_recording_format)
            apply_mode = "next_segment" if root_only or zone_only else format_apply_mode
            if not format_change_ready(job, change_key, apply_mode, None if root_only or zone_only else format_requested_epoch):
                return
        log_event("info", "recording_config_changed_restart", camera_id=job.camera_id, camera_name=job.camera_name, recording_format=effective_recording_format)
        write_audit_event(
            event_type="camera_restarted",
            message=f"Recorder restarted camera {job.camera_name}: config_changed",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"reason": "config_changed", "recording_format": effective_recording_format},
        )
        finished = stop_camera(
            row.id,
            "recording_archive_target_change" if root_changed else "recording_format_change" if format_changed else "config_changed",
            graceful_format_change=format_changed or root_changed or zone_only,
        )
        if not finished and job.process and job.process.poll() is None:
            return
        job.config_signature = desired_signature

    if job.state == RecorderState.RESTARTING or not job.process:
        job.recording_format = effective_recording_format
        start_camera(row)


def publish_group_triggers(row, job):
    group = job.group_window
    if (group is None or not job.db_job_id or not job.process or job.process.poll() is not None
            or job.event_decision is None or job.event_decision.request != "group"):
        return
    fresh = group.writer_triggers(row, episode_key=job.group_writer_episode,
                                  writer_started=job.started_at, saved=job.group_writer_triggers)
    if fresh:
        recording_job_store().record_group_triggers(job, fresh)
        job.group_writer_triggers.update(fresh)


def publish_event_control(row, job, policy, *, low_disk, enabled):
    decision = job.event_decision
    link = job.link_intent
    if not enabled:
        status = "paused"
    elif low_disk:
        status = "storage_suspended"
    elif job.waiting_for_storage_activation:
        status = "storage_waiting"
    elif decision.request is None:
        status = link_status(link) if link is not None else "schedule_waiting" if policy["mode"] == "scheduled" else "waiting"
    else:
        status = job.state
    snapshot = {
        "instance": RECORDER_INSTANCE_ID, "policy_revision": policy["revision"],
        "status": status, "request": decision.request, "source_status": decision.source_status,
        "episode_until": iso_ts(decision.episode_until), "extended": decision.extended,
        "job_id": job.db_job_id,
    }
    if job.group_window is not None:
        snapshot["group_revision"] = job.group_window.settings.revision
    if job.event_buffer is not None:
        writer = job.process if isinstance(job.process, BufferedWriter) else None
        snapshot.update(job.event_buffer.status(writer))
    if link is not None:
        source_id = policy["linked_camera_id"]
        source = jobs.get(source_id)
        source_active = bool(enabled and not low_disk and link.allows_start(time.monotonic()))
        source_confirmed = bool(source_active and source and source.process and source.process.poll() is None
                                and source.status_payload()["confirmed_recording"])
        snapshot["link"] = {
            "source_camera_id": source_id, "origin_camera_id": link.origin_id, "source_mode": link.mode,
            "source_intent": decision.request,
            "source_event_status": link.event_health,
            "source_writer_state": source.state if source_active and source else None,
            "source_recording_confirmed": source_confirmed,
        }
        if link.mode == "continuous":
            snapshot["prebuffer_status"] = "not_applicable"
    state = row.recording_signal_state if isinstance(row.recording_signal_state, dict) else {}
    if job.ai_status is not None:
        snapshot["ai"] = job.ai_status
        previous = state.get("recorder") or {}
        # Progress and repeated positive results are held in memory. Publish
        # ordinary deadline movement in coarse steps, not at the analysis rate.
        old_until = timestamp(previous.get("episode_until"))
        if (previous.get("policy_revision") == policy["revision"] and old_until is not None
                and decision.episode_until is not None and old_until <= decision.episode_until < old_until + 15):
            snapshot["episode_until"] = previous["episode_until"]
    if state.get("recorder") == snapshot:
        return
    with engine.begin() as conn:
        # Merge only the Recorder-owned member. A signal or subscription
        # update accepted during this poll must survive the status update.
        conn.execute(text("""
            UPDATE cameras SET recording_signal_state = CAST(
                (CASE WHEN jsonb_typeof(CAST(recording_signal_state AS jsonb)) = 'object'
                      THEN CAST(recording_signal_state AS jsonb) ELSE '{}'::jsonb END)
                || jsonb_build_object('recorder', CAST(:snapshot AS jsonb)) AS json)
            WHERE id = :camera_id AND deleted_at IS NULL AND status <> 'deleting'
              AND enabled = :enabled
              AND recording_policy ->> 'revision' = :revision
              AND (recording_signal_state ->> 'recording_cutoff_at') IS NOT DISTINCT FROM :cutoff
            """), {"snapshot": json.dumps(snapshot), "camera_id": row.id, "enabled": enabled,
                   "revision": str(policy["revision"]),
                   "cutoff": (recording_cutoff(row) if link is not None or job.group_window is not None
                              or policy["mode"] == "scheduled" else job.event_episode.cutoff)})


def camera_control_rows(executor, *, camera_id=None):
    scope = "WHERE c.id = :camera_id" if camera_id is not None else ""
    query = text(f"""
            SELECT c.id, c.name, c.storage_folder_name, c.enabled, c.protocol, c.host, c.port,
                   c.rtsp_main_url, c.rtsp_sub_url, c.rtsp_transport, c.recording_mode,
                   c.onvif_path, c.onvif_channel_id, c.onvif_profile_token, c.onvif_sub_profile_token,
                   c.default_record_stream, c.default_live_stream, c.segment_minutes, c.retention_days, c.storage_quota_gb,
                   c.recording_archive_root_id,
                   c.deleted_at, c.status, c.recording_policy, c.recording_signal_state,
                   (c.protocol = 'onvif' AND CASE WHEN c.recording_policy IS NULL THEN c.events_enabled
                    ELSE COALESCE(c.recording_policy ->> 'source' = 'camera'
                          AND c.recording_policy ->> 'mode' IN ('continuous', 'scheduled', 'events')
                          AND c.recording_policy ->> 'schema_version' = '1', FALSE) END) AS events_enabled,
                   flags.event_recording_emergency_enabled, flags.recording_suspended_by_low_disk AS event_low_disk,
                   flags.timezone AS analysis_timezone, flags.group_recording,
                   l.worker_key IS NOT NULL AS event_receiver_current
              FROM cameras c
              LEFT JOIN (
                  SELECT event_recording_emergency_enabled, recording_suspended_by_low_disk, timezone, group_recording
                    FROM system_settings ORDER BY id LIMIT 1
              ) flags ON true
              LEFT JOIN storage_worker_leases l
                ON l.worker_key = c.recording_signal_state -> 'channel' ->> 'lease_key'
               AND l.owner_instance_id = c.recording_signal_state -> 'channel' ->> 'lease_owner'
               AND CAST(l.fencing_token AS text) = c.recording_signal_state -> 'channel' ->> 'lease_fence'
               -- The lease service stores a naive database local timestamp.
               AND l.lease_expires_at > LOCALTIMESTAMP
             {scope}
             ORDER BY c.id ASC
            """)
    return (executor.execute(query, {"camera_id": camera_id}) if camera_id is not None else executor.execute(query)).fetchall()


def ai_generation(row, policy):
    # This digest is internal only, including stream configuration so that
    # in-flight activity from a prior URL can never open an episode now.
    value = (row.id, policy, row.rtsp_main_url, row.rtsp_sub_url, row.rtsp_transport,
             row.default_live_stream, row.default_record_stream,
             getattr(row, "analysis_timezone", None) if policy.get("ai_rules") else None)
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def camera_control_intents(rows, *, low_disk, fresh=False, target_cache=None, archive_snapshot=None, archive_routes=None):
    now, clock = time.time(), time.monotonic()
    decisions, origins = {}, {}
    has_links = any(link_configured(row) for row in rows)
    for row in rows:
        if link_configured(row):
            continue
        policy = event_policy(row)
        job = jobs.get(row.id)
        route = (archive_routes or {}).get(row.id)
        if route is None and archive_snapshot:
            route = archive_route_for(row, job, archive_snapshot, clock)
        suspended = not route.target if route is not None else bool(
            write_target_problem(row, low_disk or getattr(row, "event_low_disk", None) is not False, target_cache))
        schedule = schedule_policy(row)
        if schedule is not None:
            decision = schedule_decision(row, schedule, now)
            decisions[row.id] = decision
            if job is not None and not fresh and job.ai_generation is not None:
                observation = local_ai.observe(row.id, job.ai_generation)
                job.ai_status = observation.info if observation else None
            if has_links:
                origins[row.id] = origin_intent(row, suspended=suspended, decision=decision)
            continue
        if policy is None:
            if has_links:
                origins[row.id] = origin_intent(row, suspended=suspended)
            continue
        episode = job.event_episode if job else Episode()
        if fresh:
            episode = replace(episode)
        observation = (local_ai.observe(row.id, ai_generation(row, policy))
                       if policy["source"] == "ai" and camera_present(row) else None)
        if job is not None and not fresh:
            job.ai_status = observation.info if observation else None
        decision = episode.reconcile(row, policy, now=now, clock=clock, started=RECORDER_STARTED_AT,
                                     blocked=suspended or not camera_present(row) or not row.enabled, ai=observation)
        decisions[row.id] = decision
        if has_links:
            origins[row.id] = origin_intent(row, suspended=suspended, decision=decision, episode=episode)
    return decisions, resolve_links(rows, origins) if has_links else {}


def sync_cameras() -> None:
    db = SessionLocal()
    try:
        format_choice = read_recording_format_choice()
        if format_choice is None:
            return
        low_disk = read_recording_suspended_by_low_disk()
        rows = camera_control_rows(db)
        seen_ids = {row.id for row in rows}
        ai_configs = {}
        ai_revisions = {}
        ai_notification_windows = {}
        ai_notification_gates = {}
        ai_camera_views = {}
        analysis_now = time.time()
        for row in rows:
            job = get_or_create_job(row)
            job.ai_generation = job.ai_status = None
            policy = ai_policy(row)
            gate = notification_gate(row, policy) if policy else None
            # With both recording and alerts following these hours, do not
            # read/decode video solely for AI outside the window.
            if policy and camera_present(row) and (gate is None or schedule_decision(row, policy, analysis_now).request == "continuous"):
                ai_camera_views[row.id] = ai_view_kind(row, AI_EVENT_ROOT)
                if row.enabled:
                    ai_revisions[row.id] = policy["revision"]
                    ai_notification_windows[row.id] = policy["postrecord_minutes"] * 60
                    if gate is not None:
                        ai_notification_gates[row.id] = gate
                job.ai_generation = ai_generation(row, policy)
                kinds = policy.get("event_kinds")
                ai_configs[row.id] = (job.ai_generation, frozenset(
                    kind for kind in kinds if isinstance(kind, str) and kind in AI_KINDS) if isinstance(kinds, list) else frozenset())
                if policy.get("ai_rules") is not None:
                    ai_configs[row.id] += ((policy["ai_rules"], getattr(row, "analysis_timezone", None),
                                            ai_camera_views[row.id]),)
            if not event_policy(row) and job.event_episode.revision is not None:
                job.event_episode = Episode()
        local_ai.configure(ai_configs, gpu_allowed=AI_GPU_ALLOWED, policy_revisions=ai_revisions,
                           notification_windows=ai_notification_windows, notification_gates=ai_notification_gates,
                           camera_views=ai_camera_views)
        for row in rows:
            if row.id in ai_configs and isinstance(row.recording_signal_state, dict):
                retry = row.recording_signal_state.get("ai_retry") or {}
                if retry.get("instance") == RECORDER_INSTANCE_ID and retry.get("revision") == ai_policy(row)["revision"]:
                    local_ai.retry(retry.get("token"))

        # Pass 1: resolve all requests from the same snapshot, before touching
        # any media process. Camera id or writer startup order cannot gate a link.
        snapshot = archive_destinations()
        archive_routes = {}
        clock = time.monotonic()
        for row in rows:
            job = jobs[row.id]
            next_route = archive_route_for(row, job, snapshot, clock)
            apply_archive_route(job, next_route)
            archive_routes[row.id] = next_route
            former = snapshot[1].get(job.archive_root_id)
            job.storage_writer_unavailable = bool(job.archive_root_id and (former is None or not former.ready))
        decisions, links = camera_control_intents(rows, low_disk=low_disk, archive_routes=archive_routes)
        settings = group_config(getattr(rows[0], "group_recording", None)) if rows else None
        now = time.time()
        pulses = []
        pulse_sources = {}
        camera_triggers = []
        if settings is not None:
            for row in rows:
                if not camera_present(row) or not row.enabled or schedule_policy(row) is not None:
                    continue
                generation = jobs[row.id].ai_generation
                observation = local_ai.observe(row.id, generation) if generation else None
                pulse = source_activity(row, observation, now)
                if pulse is not None:
                    pulses.append(pulse)
                    origin = (row.id, "ai" if observation is not None else "camera")
                    pulse_sources[pulse] = min(pulse_sources.get(pulse, origin), origin)
                    openings = source_triggers(row, observation, now, pulse)
                    camera_triggers.extend(openings)
                    # If a newer sample already replaced the opening, it can
                    # still be the first activity in this episode/prebuffer.
                    for stamp, camera_id, source in openings:
                        pulses.append(stamp)
                        origin = (camera_id, source)
                        pulse_sources[stamp] = min(pulse_sources.get(stamp, origin), origin)
        shared_recording_window.reconcile(settings, pulses, now=now, clock=clock, boot=RECORDER_STARTED_AT,
                                          sources=pulse_sources, camera_triggers=camera_triggers)
        progress_checked = segment_accounting().batch_writing_progress(
            (job, job.archive_root_path / job.current_media_relative_path)
            for row in rows
            for job in (jobs[row.id],)
            if row.enabled and camera_present(row) and archive_routes[row.id].target is not None
            and job.db_job_id and job.current_media_relative_path and job.process and job.process.poll() is None
        )
        publish = []
        for row in rows:
            job = jobs[row.id]
            enabled = bool(row.enabled and camera_present(row))
            job.link_intent = link = links.get(row.id)
            policy = linked_policy(row) if link is not None else schedule_policy(row) or event_policy(row)
            job.event_decision = link.decision if link is not None else decisions.get(row.id)
            job.group_window = None
            use_group = (settings is not None and policy is not None and policy["mode"] in {"events", "linked"}
                         and not (job.event_decision and job.event_decision.request == "emergency"))
            if use_group:
                job.group_window = shared_recording_window
                job.link_intent = link = None
                policy = group_buffer_policy(policy, settings.before, ai=bool(job.ai_generation))
                job.event_decision = shared_recording_window.decision(job.event_decision, clock)
            route = archive_routes[row.id]
            suspended = route.target is None
            storage_problem = route.problem if suspended else None
            if use_group:
                wants_buffer = settings.before > 0
            elif link is not None:
                wants_buffer = link.warm or link.allows_start(time.monotonic())
            else:
                wants_buffer = bool(policy and policy["mode"] != "scheduled" and row.protocol == "onvif" and row.events_enabled)
            try:
                # Manual pause and low disk gate only the writer, not this
                # explicitly selected local analysis input or existing Live.
                reconcile_event_buffer(row, job, policy, allowed=bool(job.ai_generation) or enabled and not suspended and wants_buffer,
                                       suspended=suspended, enabled=enabled)
                sync_camera_writer(row, job, format_choice, suspended, enabled=enabled,
                                   storage_problem=storage_problem, progress_checked=progress_checked)
                publish_storage_route(job, enabled)
                if policy is not None:
                    publish.append((row, job, policy, suspended, enabled))
                if enabled and not suspended:
                    publish_group_triggers(row, job)
            except Exception as exc:
                log_event("error", "camera_recording_reconcile_failed", camera_id=row.id, error=redact_text(str(exc)))

        # Pass 3: actual media evidence only after servicing each selected
        # camera. It informs status, but is never authority for another writer.
        for row, job, policy, suspended, enabled in publish:
            publish_event_control(row, job, policy, low_disk=suspended, enabled=enabled)

        for camera_id in jobs.keys() - seen_ids:
            stop_camera(camera_id, "removed_or_disabled")
            if jobs[camera_id].event_buffer:
                jobs[camera_id].event_buffer.close()
            jobs.pop(camera_id, None)
    finally:
        db.close()


def check_children() -> None:
    for camera_id, job in list(jobs.items()):
        proc = job.process
        if not proc:
            continue
        exit_code = proc.poll()
        if exit_code is None:
            continue

        if job.stderr_thread and job.stderr_thread.is_alive():
            job.stderr_thread.join(timeout=1)

        error_text = (proc.failure if isinstance(proc, BufferedWriter) else stderr_tail_text(job)) or "recording writer stopped unexpectedly"
        error_type = classify_error(error_text, exit_code)
        storage_fault = writer_disk_problem(error_text, getattr(proc, "write_errno", None))
        if storage_fault and job.archive_root_id:
            writer_root_faults[job.archive_root_id] = (storage_fault, time.monotonic() + 30)
            error_type = ERROR_STORAGE_UNAVAILABLE
        try:
            recover_interrupted_segments(job)
            mark_segments_failed_for_job(job, error_text)
        except Exception as exc:
            # Catalog failure must not strand a dead process or block other cameras.
            log_event("warning", "segment_recovery_failed", camera_id=job.camera_id, error=redact_text(str(exc)))
        job.process = None
        job.photo_relay = None
        job.pid = None
        job.stopped_at = time.time()
        log_event(
            "error",
            "ffmpeg_crashed",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            exit_code=exit_code,
            error_type=error_type,
            error=error_text,
        )
        write_audit_event(
            event_type="ffmpeg_crashed",
            severity="error",
            message=f"Recorder FFmpeg crashed for camera {job.camera_name}: {error_type}",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"error_type": error_type, "exit_code": exit_code, "error": error_text},
        )
        schedule_retry(job, error_text, error_type, exit_code=exit_code)


def confirm_recording_startups() -> None:
    for job in list(jobs.values()):
        proc = job.process
        if job.state not in {RecorderState.STARTING, RecorderState.RECORDING} or not proc or not job.started_at:
            continue
        if proc.poll() is not None:
            continue
        if time.time() - job.started_at < STARTUP_CONFIRM_SECONDS:
            continue
        if not job.last_media_progress_at or time.time() - job.last_media_progress_at > MEDIA_PROGRESS_HEARTBEAT_GRACE_SECONDS:
            continue
        if job.state == RecorderState.STARTING:
            job.set_state(RecorderState.RECORDING)
            update_camera_status_from_job(job)
            update_recording_job(job, state=RecorderState.RECORDING, last_error=None, last_error_type=None, last_exit_code=None)
            log_event("info", "recording_start_confirmed", camera_id=job.camera_id, camera_name=job.camera_name, pid=job.pid)
        if not job.stable_progress_since or time.time() - job.stable_progress_since < RECOVERY_STABLE_SECONDS:
            continue
        if not (job.retry_count or job.stale_recovery_count or job.next_retry_at or job.last_error or job.last_error_type):
            continue

        job.retry_count = 0
        job.stale_recovery_count = 0
        job.last_stale_recovery_at = None
        job.next_retry_at = None
        job.last_error = None
        job.last_error_type = None
        job.last_exit_code = None
        update_camera_status_from_job(job)
        clear_recording_job_error(job)
        log_event("info", "recording_start_confirmed", camera_id=job.camera_id, camera_name=job.camera_name, pid=job.pid)
        write_audit_event(
            event_type="recovery_succeeded",
            message=f"Recorder recovery succeeded for camera {job.camera_name}",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"pid": job.pid, "state": job.state},
        )


def active_jobs_status() -> list[dict[str, Any]]:
    return [job.status_payload() for job in sorted(jobs.values(), key=lambda item: item.camera_id)]


def write_recorder_heartbeat(loop_state: str = "loop") -> None:
    try:
        rows = list(jobs.values())
        active_count = sum(1 for job in rows if job.state in {RecorderState.STARTING, RecorderState.RECORDING, RecorderState.STOPPING, RecorderState.RESTARTING})
        recording_count = sum(
            1
            for job in rows
            if job.state == RecorderState.RECORDING
            and job.last_media_progress_at
            and time.time() - job.last_media_progress_at <= MEDIA_PROGRESS_HEARTBEAT_GRACE_SECONDS
        )
        current_failure_jobs = [
            job
            for job in rows
            if job.state in {RecorderState.ERROR, RecorderState.RESTARTING}
            or (bool(job.last_error) and job.state not in ERROR_CLEARING_STATES)
        ]
        failed_count = len(current_failure_jobs)
        last_error_job = next((job for job in sorted(current_failure_jobs, key=lambda item: item.last_state_change_at, reverse=True) if job.last_error), None)
        last_exit_code = next((job.last_exit_code for job in sorted(current_failure_jobs, key=lambda item: item.last_state_change_at, reverse=True) if job.last_exit_code is not None), None)
        service_status = "error" if failed_count and recording_count == 0 else ("degraded" if failed_count else "healthy")
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO recorder_runtime_status (
                        recorder_instance_id,
                        service_status,
                        loop_state,
                        started_at,
                        heartbeat_at,
                        active_jobs_count,
                        recording_cameras_count,
                        failed_cameras_count,
                        last_error,
                        last_exit_code,
                        updated_at
                    )
                    VALUES (
                        :recorder_instance_id,
                        :service_status,
                        :loop_state,
                        timezone('UTC', to_timestamp(:started_at)),
                        timezone('UTC', NOW()),
                        :active_jobs_count,
                        :recording_cameras_count,
                        :failed_cameras_count,
                        :last_error,
                        :last_exit_code,
                        timezone('UTC', NOW())
                    )
                    ON CONFLICT (recorder_instance_id) DO UPDATE
                    SET service_status = EXCLUDED.service_status,
                        loop_state = EXCLUDED.loop_state,
                        started_at = EXCLUDED.started_at,
                        heartbeat_at = EXCLUDED.heartbeat_at,
                        active_jobs_count = EXCLUDED.active_jobs_count,
                        recording_cameras_count = EXCLUDED.recording_cameras_count,
                        failed_cameras_count = EXCLUDED.failed_cameras_count,
                        last_error = EXCLUDED.last_error,
                        last_exit_code = EXCLUDED.last_exit_code,
                        updated_at = NOW()
                    """
                ),
                {
                    "recorder_instance_id": RECORDER_INSTANCE_ID,
                    "service_status": service_status,
                    "loop_state": loop_state,
                    "started_at": RECORDER_STARTED_AT,
                    "active_jobs_count": active_count,
                    "recording_cameras_count": recording_count,
                    "failed_cameras_count": failed_count,
                    "last_error": truncate_error(redact_text(last_error_job.last_error)) if last_error_job else None,
                    "last_exit_code": last_exit_code,
                },
            )
    except Exception as exc:
        log_event("warning", "recorder_heartbeat_write_failed", error=redact_text(str(exc)))


def shutdown_handler(signum, frame) -> None:
    global running
    running = False
    log_event("info", "shutdown_signal_received", signal=signum)


def signal_shutdown_writers():
    """Request graceful closure for every writer without consulting the database."""
    requested = set()
    for camera_id, job in tuple(jobs.items()):
        try:
            if job.process and job.process.poll() is None:
                job.process.terminate()
                requested.add(camera_id)
        except Exception as exc:
            log_event("warning", "shutdown_signal_failed", camera_id=camera_id, error_type=type(exc).__name__)
    return requested


def finish_shutdown_writers(requested):
    for camera_id, job in tuple(jobs.items()):
        try:
            stop_camera(camera_id, "shutdown", stop_requested=camera_id in requested)
        except Exception as exc:
            log_event("warning", "shutdown_recording_cleanup_failed", camera_id=camera_id, error_type=type(exc).__name__)
        finally:
            if job.event_buffer:
                try:
                    job.event_buffer.close()
                except Exception as exc:
                    log_event("warning", "shutdown_buffer_cleanup_failed", camera_id=camera_id, error_type=type(exc).__name__)


signal.signal(signal.SIGTERM, shutdown_handler)
signal.signal(signal.SIGINT, shutdown_handler)

try:
    ensure_recording_metadata_schema()
    mark_stale_writing_segments_on_startup()
    reconcile_previous_recorder_instances()
    log_event("info", "metadata_schema_ready")
except Exception as exc:
    log_event("error", "metadata_schema_failed", error=str(exc))

log_event("info", "service_started", storage_root=str(STORAGE_ROOT))
startup_recovery = StartupSegmentRecovery(
    engine, RECORDER_INSTANCE_ID, segment_accounting(), segment_repairs, log_event,
    root_mapper=mapped_archive_mount,
)
startup_recovery.start()
write_audit_event(
    event_type="service_started",
    message="Recorder service started",
    metadata={"recorder_instance_id": RECORDER_INSTANCE_ID},
)

AI_TRANSITION_MESSAGES = {
    "failed": ("warning", "Локальная аналитика AI прервана", "Local AI analysis interrupted"),
    "exhausted": ("error", "Попытки восстановления AI исчерпаны", "AI recovery attempts exhausted"),
    "recovered": ("info", "Локальная аналитика AI восстановлена", "Local AI analysis restored"),
}

while running:
    try:
        check_children()
        confirm_recording_startups()
        sync_cameras()
        write_recorder_heartbeat("loop")
        for transition, details in local_ai.drain_transitions():
            severity, localized, english = AI_TRANSITION_MESSAGES[transition]
            write_audit_event(event_type="ai_" + transition, severity=severity, message=localized, message_en=english,
                              target_type="recorder", metadata=details)
    except Exception as exc:
        log_event("error", "loop_error", error=str(exc))
        write_recorder_heartbeat("loop_error")
    time.sleep(LOOP_INTERVAL_SECONDS)

log_event("info", "shutdown_started", active_jobs=active_jobs_status())
requested_stops = signal_shutdown_writers()
for name, component in (("recovery", startup_recovery), ("analysis", local_ai), ("events", ai_events)):
    try:
        component.stop()
    except Exception as exc:
        log_event("warning", "shutdown_component_failed", component=name, error_type=type(exc).__name__)
write_recorder_heartbeat("shutdown")
finish_shutdown_writers(requested_stops)

log_event("info", "stopped")
write_audit_event(
    event_type="service_stopped",
    message="Recorder service stopped",
    metadata={"recorder_instance_id": RECORDER_INSTANCE_ID},
)
