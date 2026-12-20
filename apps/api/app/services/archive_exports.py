from __future__ import annotations

import errno
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

try:
    import fcntl
except ImportError:  # native Windows development; NAS containers run on Linux
    fcntl = None

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.recording import ArchiveExportJob, RecordingSegment
from app.models.user import User
from app.services.audit_log import create_event, request_ip, request_user_agent
from app.services.archive_export_storage import export_job_index, export_job_model, get_export_job, lock_export_request_id
from app.services.archive_export_state import PORTABLE_FORMAT, decoded_status, job_status, stored_statuses
from app.services.archive_timing import indexed_segment_overlap, segment_end as _segment_end, segment_end_sql, segment_interval as _segment_interval
from app.services.media_process import media_process
from app.services.recording_storage import resolve_segment_file_path
from app.services.timezone_contract import (
    format_storage_utc_iso, local_filename_timestamp, storage_utc_to_system,
    system_local_naive_to_storage_utc, timezone_context,
)

OWNERSHIP_KM_VMS = "KM VMS"
RECORDER_SOURCE = "recorder"
SEGMENT_STATUS_FINALIZED = "finalized"
EXPORT_STATUS_QUEUED = "queued"
EXPORT_STATUS_RUNNING = "running"
EXPORT_STATUS_RENDERING = "rendering"
EXPORT_STATUS_SCHEDULED = "scheduled"
EXPORT_STATUS_CANCELLING = "cancelling"
EXPORT_STATUS_CANCELLED = "cancelled"
EXPORT_STATUS_INTERRUPTED = "interrupted"
EXPORT_STATUS_DONE = "done"
EXPORT_STATUS_FAILED = "failed"
EXPORT_STATUS_EXPIRED = "expired"
EXPORT_STATUS_DELETED = "deleted"
EXPORT_STATUSES = frozenset(
    {
        EXPORT_STATUS_QUEUED,
        EXPORT_STATUS_RUNNING,
        EXPORT_STATUS_CANCELLING,
        EXPORT_STATUS_CANCELLED,
        EXPORT_STATUS_INTERRUPTED,
        EXPORT_STATUS_DONE,
        EXPORT_STATUS_FAILED,
        EXPORT_STATUS_EXPIRED,
        EXPORT_STATUS_DELETED,
    }
)

MAX_EXPORT_DURATION_SECONDS = 24 * 60 * 60
# Separate abuse/resource bound; admits a full day of one-second segments.
MAX_SOURCE_SEGMENTS = 100_000
EXPORT_SOURCE_BATCH = 512
EXPORT_PREVIEW_DISPLAY_LIMIT = 256
MAX_ESTIMATED_SOURCE_BYTES = None
MAX_ACTIVE_JOBS_PER_USER = 3
MAX_NOTE_LENGTH = 500
MAX_TITLE_LENGTH = 200
EXPORT_JOB_EXPIRES_AFTER = timedelta(hours=24)
FUTURE_RANGE_TOLERANCE = timedelta(hours=24)
GAP_TOLERANCE_SECONDS = 2
ALLOWED_FORMAT_HINTS = frozenset({"mkv", "mp4"})
GENERATION_TIMEOUT_SECONDS = 120
EXPORT_PROGRESS_TIMEOUT_SECONDS = 180
EXPORT_RENDER_BATCH = 128
EXPORT_FREE_SPACE_RESERVE_BYTES = 256 * 1024 * 1024
# ffmpeg -fs stops on a muxed packet, not an exact byte boundary.
EXPORT_MUX_HEADROOM_BYTES = 256 * 1024
OUTPUT_DURATION_TOLERANCE_SECONDS = 0.20
EXPORT_OUTPUT_DIR = "stage11_stage2_clips"
EXPORT_TEMP_DIR = "stage11_stage2_tmp"
EXPORT_MANIFEST_DIR = "stage11_stage3_manifests"
LEGACY_RENDER_RECEIPT_VERSION = 2
SOURCE_SNAPSHOT_RECEIPT_VERSION = 3
RENDER_RECEIPT_VERSION = 4
RENDER_RECEIPT_MAX_BYTES = 128 * 1024 * 1024
MIXED_VIDEO_ENCODE_RATE = 8_000_000
MANIFEST_SCHEMA_VERSION = "1.0"
MANIFEST_TYPE = "evidence_export_manifest"
MANIFEST_FORBIDDEN_STRINGS = (
    "rtsp://",
    "password",
    "secret",
    "token",
    "jwt",
    "authorization",
    "cookie",
    ".env",
    "internal_output_path",
    "internal_manifest_path",
    "file_path",
    "relative_path",
    "ffmpeg stderr",
    "traceback",
    "/volume",
)
EXPORT_CLEANUP_MAX_JOBS = 100
EXPORT_OWNED_DIRS = frozenset({EXPORT_OUTPUT_DIR, EXPORT_MANIFEST_DIR})
PROBLEM_INTEGRITY_STATUSES = {
    "missing_file",
    "orphan_metadata",
    "orphan_file",
    "pre_metadata_km_vms_file",
    "legacy_archive_file",
    "foreign_file",
    "unknown_file",
    "zero_size_file",
    "partial_file",
    "corrupted_file",
    "stale_writing_segment",
    "invalid_path",
    "path_outside_storage",
    "unreadable_file",
    "storage_unavailable",
}
TECHNICAL_DELETED_CAMERA_RE = re.compile(r"__deleted_\d+_\d+$")
BUFFERED_ARCHIVE_PART_RE = re.compile(r"-ev4-(main|sub)-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-\d{6}[+-]\d{4}\.(mp4|mkv)$")
_TRACK_FIELDS = ("codec_name", "time_base", "profile", "extradata_hash")
_VIDEO_FIELDS = ("level", "width", "height", "pix_fmt", "sample_aspect_ratio", "field_order",
                 "color_range", "color_space", "color_transfer", "color_primaries", "chroma_location")
_AUDIO_FIELDS = ("sample_rate", "channels", "channel_layout", "sample_fmt")
_PROBE_FIELDS = ("codec_type", "avg_frame_rate", "r_frame_rate", *_TRACK_FIELDS, *_VIDEO_FIELDS, *_AUDIO_FIELDS)
_SOURCE_SNAPSHOT_FIELDS = frozenset((
    "id", "camera_id", "started_at", "ended_at", "duration_sec", "size_bytes", "stream_type",
    "container", "mime_type", "extension", "checksum", "overlap_start", "overlap_end", "overlap_duration_seconds",
))
_GENERATION_LOCKS: dict[str, threading.Lock] = {}
_GENERATION_LOCKS_GUARD = threading.Lock()
_EXPORT_VOLUME_THREAD_LOCK = threading.Lock()
_CHECKSUM_CACHE_LIMIT = 256
_CHECKSUM_CACHE_QUIET_NS = 2_000_000_000
_CHECKSUM_LOCAL_CLOCK_GUARD_NS = 50_000_000
_CHECKSUM_LOCAL_FILESYSTEMS = frozenset({"ext4", "btrfs", "xfs", "tmpfs"})
_CHECKSUM_CACHE: OrderedDict[tuple[int, ...], str] = OrderedDict()
_CHECKSUM_CACHE_GUARD = threading.Lock()
_CHECKSUM_VERIFY_LOCKS = tuple(threading.Lock() for _ in range(32))
_DIRECT_PROBE_TIMEOUT_SECONDS = 4
_DIRECT_TAIL_PACKET_LIMIT = 4096
_DIRECT_TAIL_TOLERANCE = 0.002  # Matroska millisecond presentation clock.
_SINGLE_PASS_TRIM_MAX_SOURCES = 128
_RENDER_CONTROL = ContextVar("archive_render_control", default=None)


@dataclass(frozen=True)
class ExportPreflight:
    segments: list[RecordingSegment]
    estimated_source_bytes: int
    gap_warnings: list[dict[str, Any]]
    recorded_seconds: float
    episodes: list[dict[str, Any]]
    gaps: list[dict[str, Any]]


@dataclass(frozen=True)
class ResolvedExportSegment:
    segment: RecordingSegment
    path: Path
    start_ts: datetime
    end_ts: datetime
    source_size: int
    source_mtime_ns: int
    source_version: tuple[int, ...] | None = None


@dataclass(frozen=True)
class ExportClipInput:
    duration: float | None
    size: tuple[int, int]
    video: tuple
    audio: tuple | None
    frame_rate: str | None
    direct_concat: bool = False
    average_frame_rate: str | None = None
    clock_metadata: dict | None = None


@dataclass(frozen=True)
class ExportRenderPlan:
    parts: tuple[tuple[int, datetime, datetime], ...]
    mixed: bool
    normalize: bool
    inputs: dict[Path, ExportClipInput]
    common_frame_rate: str | None = None

    @property
    def covered_duration(self):
        return sum((end - start).total_seconds() for _, start, end in self.parts)

    @property
    def duration_tolerance(self):
        return max(OUTPUT_DURATION_TOLERANCE_SECONDS, min(5.0, 0.08 * len(self.parts)))


@dataclass(frozen=True)
class VerifiedArchiveOutput:
    path: Path
    file: BinaryIO
    info: os.stat_result
    checksum: str

    def assert_unchanged(self) -> None:
        if _file_version(os.fstat(self.file.fileno())) != _file_version(self.info):
            raise OSError("Verified export changed")

    def close(self) -> None:
        self.file.close()


def _safe_error(status_code: int, detail: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


def _utcnow_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _generation_lock(job_id: str) -> threading.Lock:
    with _GENERATION_LOCKS_GUARD:
        lock = _GENERATION_LOCKS.get(job_id)
        if lock is None:
            lock = threading.Lock()
            _GENERATION_LOCKS[job_id] = lock
        return lock


def _generation_lease_key(export_id: str) -> int:
    # Session-scoped, per export; not the global schema lock. No new table,
    # queue, heartbeat process or durable lock-file collection.
    import hashlib
    return int.from_bytes(hashlib.sha256(("km-vms-export:" + export_id).encode()).digest()[:8], "big", signed=True)


@contextmanager
def _generation_database_lease(db: Session, export_id: str):
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        yield
        return
    with bind.connect() as connection:
        acquired = connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": _generation_lease_key(export_id)}).scalar_one()
        if not acquired:
            raise _safe_error(409, "Export job is already generating")
        connection.commit()
        try:
            yield
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _generation_lease_key(export_id)})
            connection.commit()


def archive_export_generation_active(db: Session, export_id: str) -> bool:
    if _generation_lock(export_id).locked():
        return True
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        return False
    with bind.connect() as connection:
        acquired = connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": _generation_lease_key(export_id)}).scalar_one()
        if acquired:
            connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": _generation_lease_key(export_id)})
        return not acquired


def _safe_public_message(error_code: str) -> str:
    messages = {
        "source_missing": "Source recording is unavailable",
        "source_gap_detected": "No exportable source segments found",
        "incompatible_segments": "Source segments are not compatible for safe generation",
        "generation_timeout": "Clip generation timed out",
        "generation_failed": "Clip generation failed",
        "invalid_source_recording": "Source recording is damaged or could not be decoded",
        "export_permission_revoked": "Export permission is no longer available",
        "insufficient_export_space": "Not enough free space to prepare the clip",
        "package_no_output": "No camera clips could be prepared for this package",
        "output_validation_failed": "Generated clip validation failed",
        "expired_job": "Export job is expired",
        "invalid_job_status": "Export job status does not allow generation",
    }
    return messages.get(error_code, "Clip generation failed")


def _iso(value: datetime | None) -> str | None:
    return format_storage_utc_iso(value)


def _safe_text(value: str | None, *, max_length: int = 255) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[\x00-\x1f]+", " ", str(value))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_length] if text else None


def _manifest_text_has_forbidden(text: str) -> bool:
    lowered = text.lower()
    dynamic_forbidden = {
        str(_export_root()).lower(),
        str(settings.storage_root).lower(),
        str(settings.storage_exports).lower(),
        str(settings.storage_previews).lower(),
    }
    return any(pattern in lowered for pattern in MANIFEST_FORBIDDEN_STRINGS) or any(
        pattern and pattern in lowered for pattern in dynamic_forbidden
    )


def _safe_download_filename(job: ArchiveExportJob, suffix: str, ctx) -> str:
    start = local_filename_timestamp(job.start_ts, ctx, unknown="unknown-start")
    end = local_filename_timestamp(job.end_ts, ctx, unknown="unknown-end")
    camera = re.sub(r"[^A-Za-z0-9_-]+", "_", str(job.camera_label_snapshot or "camera")).strip("_")[:40]
    camera = camera or f"camera_{job.camera_id or 'unknown'}"
    if suffix == "zip" and getattr(job, "format_hint", None) == PORTABLE_FORMAT:
        return f"km-vms-chronology-{start}-{end}-{job.id[:8]}.zip"
    return f"km-vms-evidence-{camera}-{start}-{end}-{job.id[:8]}.{suffix}"


def _mark_failed(db: Session, job: ArchiveExportJob, error_code: str) -> ArchiveExportJob:
    job.status = job_status(job, EXPORT_STATUS_FAILED)
    job.progress_percent = 0
    job.error_code = error_code
    job.sanitized_error_message = _safe_public_message(error_code)
    job.updated_at = _utcnow_naive()
    db.add(job)
    db.commit()
    db.refresh(job)
    return job


def _export_root() -> Path:
    root = Path(settings.storage_exports).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


@contextmanager
def _export_volume_write_lease(root: Path):
    """One render per export root, even across NAS API processes."""
    if fcntl is None:
        with _EXPORT_VOLUME_THREAD_LOCK:
            yield
        return
    # Lock the existing directory inode; no new file/blocks are needed on a
    # full volume before an interrupted export can reclaim its own scratch.
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _safe_child(root: Path, *parts: str) -> Path:
    target = root.joinpath(*parts).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("export_path_outside_root") from exc
    return target


def _relative_to_export_root(path: Path) -> str:
    root = _export_root()
    return path.resolve().relative_to(root).as_posix()


def _path_from_internal(internal_path: str | None) -> Path | None:
    if not internal_path:
        return None
    root = _export_root()
    target = _safe_child(root, str(internal_path).replace("\\", "/").lstrip("/"))
    return target


def _run_media_tool(args: list[str], *, timeout: int = GENERATION_TIMEOUT_SECONDS, read_paths=(), output_file=None,
                    output_budget: int | None = None) -> subprocess.CompletedProcess:
    monitor = _RENDER_CONTROL.get()
    if monitor:
        monitor.check()
    render = args[0] == "ffmpeg" and output_file is not None
    if render:
        args = [args[0], "-nostdin", "-nostats", *args[1:]]
    argv, options = media_process(args, read_paths=read_paths, output_file=output_file)
    if output_budget is not None and sys.platform == "linux":
        # FFmpeg may write buffered packets past -fs. The kernel limits the
        # output inode independently of FFmpeg without affecting the API.
        argv = ["prlimit", f"--fsize={output_budget}:{output_budget}", "--core=0:0", "--", *argv]
    if render and sys.platform == "linux":
        argv = ["nice", "-n", "10", *argv]
    if monitor or render:
        # A long healthy copy/encode may exceed both the selected duration
        # and a wall-clock timeout. Only a stalled writer is timed out.
        with tempfile.TemporaryFile() as logs:
            if sys.platform != "win32":
                options = {**options, "start_new_session": True}
            with subprocess.Popen(argv, **options, stdout=subprocess.PIPE if not render else subprocess.DEVNULL,
                                  stderr=logs, stdin=subprocess.DEVNULL, text=True, errors="replace") as process:
                try:
                    last_size = 0
                    last_progress = time.monotonic()
                    next_disk_check = last_progress + 1
                    while True:
                        try:
                            stdout, _ = process.communicate(timeout=0.5)
                            break
                        except subprocess.TimeoutExpired:
                            if monitor:
                                monitor.check()
                            if render:
                                now = time.monotonic()
                                if output_budget is not None and now >= next_disk_check:
                                    next_disk_check = now + 1
                                    if shutil.disk_usage(output_file.parent).free < EXPORT_FREE_SPACE_RESERVE_BYTES:
                                        raise RuntimeError("insufficient_export_space")
                                size = output_file.stat().st_size if output_file.exists() else 0
                                if size > last_size:
                                    last_size, last_progress = size, time.monotonic()
                            if time.monotonic() - last_progress >= (EXPORT_PROGRESS_TIMEOUT_SECONDS if render else timeout):
                                raise subprocess.TimeoutExpired(args[0], timeout)
                except BaseException:
                    if process.poll() is None:
                        try:
                            if sys.platform == "win32":
                                process.kill()
                            else:
                                os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    process.wait()
                    raise
            logs.seek(0, os.SEEK_END)
            if logs.tell() > 64 * 1024:
                logs.seek(-64 * 1024, os.SEEK_END)
            else:
                logs.seek(0)
            return subprocess.CompletedProcess(args, process.returncode, stdout or "", logs.read().decode("utf-8", "replace"))
    return subprocess.run(
        argv, **options,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        text=True,
    )


def _ffprobe_duration(path: Path) -> float | None:
    result = _run_media_tool(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        timeout=30, read_paths=(path,),
    )
    if result.returncode != 0:
        return None
    try:
        return float(str(result.stdout or "").strip())
    except ValueError:
        return None


def _sha256_handle(handle: BinaryIO) -> str:
    import hashlib

    digest = hashlib.sha256()
    handle.seek(0)
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        _render_checkpoint()
        digest.update(chunk)
    handle.seek(0)
    return digest.hexdigest()


def _sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return _sha256_handle(handle)


def _file_version(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _open_export_file(path: Path) -> BinaryIO:
    # Anchor the verified open to the exports root and do not follow a changed
    # directory entry. O_NONBLOCK prevents an unexpected FIFO from hanging API.
    root = _export_root()
    parts = path.relative_to(root).parts
    if not parts:
        raise OSError("Export is not a regular file")
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        with ExitStack() as directories:
            parent = os.open(root, directory_flags)
            directories.callback(os.close, parent)
            for name in parts[:-1]:
                parent = os.open(name, directory_flags, dir_fd=parent)
                directories.callback(os.close, parent)
            descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    else:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path or _file_version(path.stat()) != _file_version(info):
            raise OSError("Export is not a stable regular file")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def _local_checksum_clock(handle: BinaryIO) -> bool:
    """Use the mount of the opened inode, not guesses from its path or name."""
    try:
        with open(f"/proc/self/fdinfo/{handle.fileno()}", encoding="utf-8") as fdinfo:
            mount_id = next((line.partition(":")[2].strip() for line in fdinfo if line.startswith("mnt_id:")), "")
        if mount_id:
            with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as mounts:
                for line in mounts:
                    if line.startswith(mount_id + " "):
                        filesystem = line.partition(" - ")[2].partition(" ")[0]
                        return filesystem in _CHECKSUM_LOCAL_FILESYSTEMS
    except OSError:
        pass
    return False


def _checksum_stamp_settled(handle: BinaryIO, info: os.stat_result) -> bool:
    age = time.time_ns() - info.st_ctime_ns
    if age >= _CHECKSUM_CACHE_QUIET_NS:
        return True
    if age < 0 or not _local_checksum_clock(handle):
        return False
    # Local timestamp precision alone does not prevent same-tick writes on
    # older Linux kernels. Let that tick pass before the first *full* read;
    # future same-length or restored-mtime writes must then change ctime.
    remaining = _CHECKSUM_LOCAL_CLOCK_GUARD_NS - age
    if remaining > 0:
        time.sleep(remaining / 1_000_000_000)
        if _file_version(os.fstat(handle.fileno())) != _file_version(info):
            raise OSError("Verified export changed")
    return time.time_ns() - info.st_ctime_ns >= _CHECKSUM_LOCAL_CLOCK_GUARD_NS


def _verified_file_checksum(handle: BinaryIO, info: os.stat_result, expected: str | None) -> str:
    version = _file_version(info)
    # Never warm or reuse a checksum without a stable Linux change identity.
    cacheable = (sys.platform == "linux" and bool(expected and info.st_ino)
                 and _checksum_stamp_settled(handle, info))
    if not cacheable:
        checksum = _sha256_handle(handle)
        if _file_version(os.fstat(handle.fileno())) != version:
            raise OSError("Verified export changed")
        return checksum

    with _CHECKSUM_VERIFY_LOCKS[hash(version) % len(_CHECKSUM_VERIFY_LOCKS)]:
        if _file_version(os.fstat(handle.fileno())) != version:
            raise OSError("Verified export changed")
        with _CHECKSUM_CACHE_GUARD:
            checksum = _CHECKSUM_CACHE.get(version)
            if checksum is not None:
                _CHECKSUM_CACHE.move_to_end(version)
        if checksum is None:
            checksum = _sha256_handle(handle)
            if _file_version(os.fstat(handle.fileno())) != version:
                raise OSError("Verified export changed")
            if checksum == expected:
                with _CHECKSUM_CACHE_GUARD:
                    _CHECKSUM_CACHE[version] = checksum
                    if len(_CHECKSUM_CACHE) > _CHECKSUM_CACHE_LIMIT:
                        _CHECKSUM_CACHE.popitem(last=False)
        return checksum


def normalize_export_datetime(value: datetime, field_name: str, ctx=None) -> datetime:
    if not isinstance(value, datetime):
        raise _safe_error(422, f"Invalid {field_name}")
    return system_local_naive_to_storage_utc(value, ctx or timezone_context(None))


def safe_camera_label(camera: Camera, snapshot: str | None = None) -> str:
    text = str((snapshot if camera.deleted_at is not None and snapshot else camera.name) or "").strip()
    if camera.deleted_at is not None:
        text = TECHNICAL_DELETED_CAMERA_RE.sub("", text).strip()
    if not text or TECHNICAL_DELETED_CAMERA_RE.search(text):
        return f"Camera {camera.id}"
    return text[:255]


def clean_optional_text(value: str | None, *, max_length: int, field_name: str) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]+", " ", str(value)).strip()
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_length:
        raise _safe_error(422, f"{field_name} is too long")
    return text or None


def _finalized_inventory(db: Session):
    return db.query(RecordingSegment).filter(
        RecordingSegment.ownership == OWNERSHIP_KM_VMS,
        RecordingSegment.source == RECORDER_SOURCE,
        RecordingSegment.status == SEGMENT_STATUS_FINALIZED,
        RecordingSegment.deleted_at.is_(None),
    )


def finalized_export_segments_query(db: Session):
    return _finalized_inventory(db).filter(
        RecordingSegment.relative_path.isnot(None),
        or_(RecordingSegment.integrity_status.is_(None),
            ~RecordingSegment.integrity_status.in_(PROBLEM_INTEGRITY_STATUSES)),
    )


def _coverage_plan(start: datetime, end: datetime, intervals: list[tuple[datetime, datetime]]) -> list[tuple[int, datetime, datetime]]:
    """Each requested instant appears at most once, including nested sources."""
    cursor = start
    plan = []
    ordered = sorted(enumerate(intervals), key=lambda item: (item[1][0], -(item[1][1]-item[1][0]).total_seconds(), item[0]))
    for index, (source_start, source_end) in ordered:
        clip_start, clip_end = max(start, source_start, cursor), min(end, source_end)
        if clip_end <= clip_start:
            continue
        plan.append((index, clip_start, clip_end))
        cursor = max(cursor, clip_end)
    return plan


def _checked_coverage_plan(job, intervals):
    parts = _coverage_plan(job.start_ts, job.end_ts, intervals)
    if not parts:
        raise ValueError("source_gap_detected")
    return parts


def _validate_full_coverage(job: ArchiveExportJob, intervals: list[tuple[datetime, datetime]]) -> list[dict[str, Any]]:
    _checked_coverage_plan(job, intervals)
    return []


def _coverage_details(start, end, intervals, *, ctx=None):
    """Intervals are disjoint, clipped to the request and in chronological order."""
    episodes, gaps = [], []
    cursor, offset = start, 0.0
    def describe(left, right):
        result = {"start_utc": _iso(left), "end_utc": _iso(right), "seconds": (right - left).total_seconds()}
        if ctx is not None:
            result.update(start_local=storage_utc_to_system(left, ctx).isoformat(),
                          end_local=storage_utc_to_system(right, ctx).isoformat())
        return result

    for left, right in intervals:
        if left > cursor:
            gaps.append(describe(cursor, left))
        length = (right - left).total_seconds()
        if episodes and left == cursor:
            episodes[-1].update(end_utc=_iso(right), seconds=offset + length - episodes[-1]["output_start_seconds"],
                                output_end_seconds=offset + length)
            if ctx is not None:
                episodes[-1]["end_local"] = storage_utc_to_system(right, ctx).isoformat()
        else:
            episodes.append({**describe(left, right), "output_start_seconds": offset,
                             "output_end_seconds": offset + length})
        cursor, offset = right, offset + length
    if cursor < end:
        gaps.append(describe(cursor, end))
    return offset, episodes, gaps


def _source_id_batches(query, ids):
    ordered = sorted(set(ids))
    for index in range(0, len(ordered), EXPORT_SOURCE_BATCH):
        yield from query.filter(RecordingSegment.id.in_(ordered[index:index + EXPORT_SOURCE_BATCH])).all()


def _export_source_overlap(db: Session, start_ts: datetime, end_ts: datetime):
    overlap = indexed_segment_overlap(db, start_ts, end_ts)
    if overlap is None:
        segment_end = segment_end_sql(db)
        overlaps_start = (func.julianday(segment_end) > func.julianday(start_ts)
                          if db.get_bind().dialect.name == "sqlite" else segment_end > start_ts)
        overlap = and_(RecordingSegment.started_at < end_ts, overlaps_start)
    return overlap


def preflight_source_segments(
    db: Session,
    *,
    camera_id: int,
    start_ts: datetime,
    end_ts: datetime,
    check_files: bool = True,
) -> ExportPreflight:
    candidates = (
        _finalized_inventory(db)
        .filter(RecordingSegment.camera_id == camera_id, _export_source_overlap(db, start_ts, end_ts))
        .order_by(RecordingSegment.started_at.asc(), RecordingSegment.id.asc())
        .limit(MAX_SOURCE_SEGMENTS + 1)
        .yield_per(EXPORT_SOURCE_BATCH)
    )
    return _plan_export_segments(db, candidates, start_ts, end_ts, check_files=check_files)


def _plan_export_segments(db, candidates, start_ts, end_ts, *, check_files):
    selected: list[RecordingSegment] = []
    intervals: list[tuple[datetime, datetime]] = []
    for count, segment in enumerate(candidates, 1):
        if count > MAX_SOURCE_SEGMENTS:
            raise _safe_error(413, "Too many source segments for export")
        interval = _segment_interval(segment)
        if not interval:
            continue
        segment_start, segment_end = interval
        if segment_end <= start_ts or segment_start >= end_ts:
            continue
        if not segment.relative_path or segment.integrity_status in PROBLEM_INTEGRITY_STATUSES:
            raise _safe_error(409, "Source recording file unavailable")
        selected.append(segment)
        intervals.append((segment_start, segment_end))

    if not selected:
        raise _safe_error(404, "No exportable source segments found")
    plan = _coverage_plan(start_ts, end_ts, intervals)
    estimated_bytes = 0
    for index, left, right in plan:
        segment = selected[index]
        file_size = int(segment.size_bytes or 0)
        if check_files:
            try:
                info = resolve_segment_file_path(db, segment, require_exists=True).stat()
                if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
                    raise ValueError("not a recording file")
                file_size = max(file_size, int(info.st_size))
            except (OSError, ValueError):
                raise _safe_error(409, "Source recording file unavailable") from None
        whole = (intervals[index][1] - intervals[index][0]).total_seconds()
        estimated_bytes += file_size if check_files else math.ceil(file_size * (right - left).total_seconds() / whole)
        if MAX_ESTIMATED_SOURCE_BYTES is not None and estimated_bytes > MAX_ESTIMATED_SOURCE_BYTES:
            raise _safe_error(413, "Estimated export source size is too large")

    recorded, episodes, gaps = _coverage_details(start_ts, end_ts, ((left, right) for _, left, right in plan))
    return ExportPreflight(
        segments=[selected[index] for index, _, _ in plan],
        estimated_source_bytes=estimated_bytes,
        gap_warnings=[{"type": "source_gap", "gap_seconds": item["seconds"]}
                      for item in gaps if item["seconds"] > GAP_TOLERANCE_SECONDS][:20],
        recorded_seconds=recorded, episodes=episodes, gaps=gaps,
    )


def revalidate_job_sources(db: Session, job: ArchiveExportJob) -> list[ResolvedExportSegment]:
    ids = [int(value) for value in (job.source_segment_ids or []) if str(value).isdigit()]
    if not ids or len(ids) > MAX_SOURCE_SEGMENTS:
        raise ValueError("source_missing")
    rows = sorted(_source_id_batches(finalized_export_segments_query(db).filter(
        RecordingSegment.camera_id == job.camera_id), ids), key=lambda row: (row.started_at, row.id))
    if len(rows) != len(set(ids)):
        raise ValueError("source_missing")

    resolved: list[ResolvedExportSegment] = []
    intervals: list[tuple[datetime, datetime]] = []
    estimated_bytes = 0
    for segment in rows:
        _render_checkpoint()
        interval = _segment_interval(segment)
        if not interval:
            raise ValueError("source_missing")
        segment_start, segment_end = interval
        if segment_end <= job.start_ts or segment_start >= job.end_ts:
            continue
        try:
            source_path = resolve_segment_file_path(db, segment, require_exists=True)
            info = source_path.stat()
            if not stat.S_ISREG(info.st_mode) or not info.st_size:
                raise ValueError("not a recording file")
        except (FileNotFoundError, ValueError, OSError) as exc:
            raise ValueError("source_missing") from exc
        estimated_bytes += max(info.st_size, int(segment.size_bytes or 0))
        intervals.append((max(segment_start, job.start_ts), min(segment_end, job.end_ts)))
        resolved.append(
            ResolvedExportSegment(
                segment=segment,
                path=source_path,
                start_ts=segment_start,
                end_ts=segment_end,
                source_size=info.st_size,
                source_mtime_ns=info.st_mtime_ns,
                source_version=_file_version(info),
            )
        )
    if not resolved or len(resolved) > MAX_SOURCE_SEGMENTS:
        raise ValueError("source_missing")
    _validate_full_coverage(job, intervals)
    return resolved


def validate_export_range(start_ts: datetime, end_ts: datetime, *, ctx=None) -> tuple[datetime, datetime, int]:
    ctx = ctx or timezone_context(None)
    start_dt = normalize_export_datetime(start_ts, "start_ts", ctx)
    end_dt = normalize_export_datetime(end_ts, "end_ts", ctx)
    if end_dt <= start_dt:
        raise _safe_error(422, "end_ts must be greater than start_ts")
    duration = (end_dt - start_dt).total_seconds()
    if duration > MAX_EXPORT_DURATION_SECONDS:
        raise _safe_error(413, "Export range is too long")
    if start_dt > _utcnow_naive() + FUTURE_RANGE_TOLERANCE:
        raise _safe_error(422, "Export range is too far in the future")
    return start_dt, end_dt, math.ceil(duration)


def assert_active_job_limit(db: Session, actor: User) -> None:
    index = export_job_index("id", "actor_user_id", "status")
    active_count = (
        db.query(index.id)
        .filter(
            index.actor_user_id == getattr(actor, "id", None),
            index.status.in_(stored_statuses(EXPORT_STATUS_QUEUED, EXPORT_STATUS_SCHEDULED,
                                         EXPORT_STATUS_RUNNING, EXPORT_STATUS_RENDERING, EXPORT_STATUS_CANCELLING)),
        )
        .count()
    )
    if active_count >= MAX_ACTIVE_JOBS_PER_USER:
        raise _safe_error(429, "Too many active export jobs")


def preview_archive_export(db, camera_id, start_ts, end_ts):
    start, end, _ = validate_export_range(start_ts, end_ts, ctx=timezone_context(db))
    if not db.query(Camera.id).filter_by(id=camera_id).first():
        raise _safe_error(404, "Camera not found")
    requested = (end - start).total_seconds()
    try:
        result = preflight_source_segments(db, camera_id=camera_id, start_ts=start, end_ts=end, check_files=False)
    except HTTPException as error:
        if error.status_code != 404:
            raise
        return {"recorded_seconds": 0, "requested_seconds": requested, "gap_seconds": requested}
    try:
        budget = _export_write_budget(_export_root())
    except RuntimeError:
        budget = 0
    estimate = result.estimated_source_bytes or None
    return {"recorded_seconds": result.recorded_seconds, "requested_seconds": requested,
            "gap_seconds": requested - result.recorded_seconds, "episode_count": len(result.episodes),
            "episodes": result.episodes[:EXPORT_PREVIEW_DISPLAY_LIMIT],
            "gaps": result.gaps[:EXPORT_PREVIEW_DISPLAY_LIMIT],
            "coverage_truncated": max(len(result.gaps), len(result.episodes)) > EXPORT_PREVIEW_DISPLAY_LIMIT,
            "estimated_bytes": estimate, "free_bytes": budget, "can_start": budget > 0,
            "estimate_exceeds_budget": estimate is not None and estimate > budget}


def create_archive_export_job(
    db: Session,
    *,
    actor: User,
    camera_id: int,
    start_ts: datetime,
    end_ts: datetime,
    title: str | None = None,
    reason: str | None = None,
    note: str | None = None,
    format_hint: str | None = None,
    background: bool = False,
    request_id: uuid.UUID | None = None,
    request=None,
) -> ArchiveExportJob:
    start_dt, end_dt, duration = validate_export_range(start_ts, end_ts, ctx=timezone_context(db))
    title_text = clean_optional_text(title, max_length=MAX_TITLE_LENGTH, field_name="title")
    reason_text = clean_optional_text(reason or note, max_length=MAX_NOTE_LENGTH, field_name="reason")
    hint = str(format_hint or "").strip().lower() or None
    if hint and hint not in ALLOWED_FORMAT_HINTS:
        raise _safe_error(422, "Unsupported format_hint")

    job_id = str(request_id or uuid.uuid4())
    if background and db.get_bind().dialect.name == "postgresql":
        # Serialize submissions by this account, including duplicate HTTP retries.
        db.execute(text("SELECT pg_advisory_xact_lock(:namespace, :actor)"),
                   {"namespace": 814218, "actor": actor.id})
    if request_id:
        lock_export_request_id(db, job_id)
    existing = get_export_job(db, job_id) if request_id else None
    if existing is not None:
        if (existing.package_items is not None or existing.actor_user_id != actor.id or existing.camera_id != camera_id or existing.start_ts != start_dt
                or existing.end_ts != end_dt or existing.title != title_text or existing.reason != reason_text):
            raise _safe_error(409, "Export request identifier already used")
        return existing

    camera = db.query(Camera).filter(Camera.id == int(camera_id)).first()
    if not camera:
        raise _safe_error(404, "Camera not found")

    # Opportunistic, bounded cleanup only on a requested operation. No timer,
    # no archive scan, and completed user clips are never expired by age.
    if not background:
        cleanup_archive_export_artifacts(db, actor=actor, limit=10, request=request, audit_empty=False)
    assert_active_job_limit(db, actor)
    preflight = preflight_source_segments(db, camera_id=camera.id, start_ts=start_dt, end_ts=end_dt,
                                          check_files=not background)
    now = _utcnow_naive()
    job = ArchiveExportJob(
        id=job_id,
        actor_user_id=getattr(actor, "id", None),
        camera_id=camera.id,
        camera_label_snapshot=safe_camera_label(camera, preflight.segments[0].camera_name_snapshot),
        start_ts=start_dt,
        end_ts=end_dt,
        duration_seconds=duration,
        status=EXPORT_STATUS_SCHEDULED if background else EXPORT_STATUS_QUEUED,
        progress_percent=0,
        title=title_text,
        reason=reason_text,
        format_hint=hint,
        source_segment_ids=[segment.id for segment in preflight.segments],
        source_segment_count=len(preflight.segments),
        estimated_source_bytes=preflight.estimated_source_bytes,
        gap_warnings=preflight.gap_warnings,
        created_at=now,
        updated_at=now,
        expires_at=now + EXPORT_JOB_EXPIRES_AFTER,
    )
    db.add(job)
    db.commit()
    db.refresh(job)

    create_event(
        db=db,
        actor=actor,
        category="archive",
        event_type="archive_export_requested",
        severity="info",
        message_ru="Archive export requested",
        message_en="Archive export requested",
        target_type="archive_export_job",
        target_id=job.id,
        target_name=job.camera_label_snapshot,
        metadata={
            "export_job_id": job.id,
            "camera_id": job.camera_id,
            "camera_label": job.camera_label_snapshot,
            "start_ts": job.start_ts,
            "end_ts": job.end_ts,
            "duration_seconds": job.duration_seconds,
            "source_segment_count": job.source_segment_count,
            "estimated_source_bytes": job.estimated_source_bytes,
            "status": job.status,
            "gap_warning_count": len(job.gap_warnings or []),
        },
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    return job


def _trim_segment(
    *,
    source: ResolvedExportSegment,
    job: ArchiveExportJob,
    target: Path,
    clip_start: datetime | None = None,
    clip_end: datetime | None = None,
    output_budget: int | None = None,
) -> None:
    clip_start = max(job.start_ts, source.start_ts, clip_start or job.start_ts)
    clip_end = min(job.end_ts, source.end_ts, clip_end or job.end_ts)
    if clip_end <= clip_start:
        raise RuntimeError("source_gap_detected")
    # Stream copy cannot safely cut between keyframes. Call only for whole
    # sources whose physical duration was checked against the archive index.
    if clip_start != source.start_ts or clip_end != source.end_ts:
        raise RuntimeError("output_validation_failed")
    result = _run_media_tool(
        [
            "ffmpeg",
            "-hide_banner",
            "-y",
            "-i",
            str(source.path),
            "-map",
            "0:v:0?",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-avoid_negative_ts",
            # Whole sources already start on their presentation clock. A
            # negative decode timestamp for a B-frame isn't extra footage.
            "disabled",
            *_mux_size_option(output_budget), str(target),
        ],
        timeout=_copy_timeout(source.source_size), read_paths=(source.path,), output_file=target,
        output_budget=output_budget,
    )
    _check_written_media(result, target, output_budget)


def _concat_segments(
    parts: list[Path], output: Path, concat_file: Path, *, output_budget: int | None = None, direct: bool = False,
) -> None:
    lines = []
    for part in parts:
        if "\n" in str(part) or "\r" in str(part):
            raise RuntimeError("incompatible_segments")
        escaped = str(part).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    if output_budget is not None:
        output_budget -= len(payload)
        if output_budget <= 0:
            raise RuntimeError("insufficient_export_space")
    concat_file.write_bytes(payload)
    result = _run_media_tool(
        [
            "ffmpeg",
            "-hide_banner",
            *(["-loglevel", "warning"] if direct else []),
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            *(["-protocol_whitelist", "file"] if direct else []),
            "-i",
            str(concat_file),
            *(["-map", "0:v:0", "-map", "0:a:0?"] if direct else []),
            "-c",
            "copy",
            *_mux_size_option(output_budget), str(output),
        ],
        timeout=_copy_timeout(sum(part.stat().st_size for part in parts)),
        read_paths=(concat_file, *parts), output_file=output, output_budget=output_budget,
    )
    _check_written_media(result, output, output_budget)
    if direct and result.stderr.strip():
        # Timestamp repair warnings are a signal to keep the established path.
        raise RuntimeError("output_validation_failed")


def _needs_buffered_clip_normalization(sources: list[ResolvedExportSegment]) -> bool:
    # The filename marker is created by Recorder for native event parts. Do
    # not change the historical fast-copy path for ordinary archives.
    return (any(BUFFERED_ARCHIVE_PART_RE.search(source.path.name) for source in sources)
            and len({(source.segment.job_id, source.segment.stream_type) for source in sources}) > 1)


def _probe_clip_source(path: Path, direct_duration: float | None = None) -> ExportClipInput:
    if direct_duration is not None and path.suffix.lower() == ".mkv":
        try:
            return _probe_clip_input(path, direct_duration)
        except (subprocess.TimeoutExpired, OSError):
            pass  # Extra edge inspection is optional; ordinary metadata may still work.
        except RuntimeError as exc:
            if str(exc) != "incompatible_segments":
                raise
    return _probe_clip_input(path)


def _probe_clip_input(path: Path, direct_duration: float | None = None) -> ExportClipInput:
    inspect_direct = direct_duration is not None and path.suffix.lower() == ".mkv"
    if inspect_direct:
        tail_start = max(0.0, direct_duration - 0.25)
        interval_args = ["-read_intervals", f"%+#32,{tail_start:.6f}%+#{_DIRECT_TAIL_PACKET_LIMIT}"]
        entries = "format=duration,format_name,start_time:packet=stream_index,pts_time,duration_time,flags:stream=index,start_pts,"
    else:
        interval_args = []
        entries = "format=duration,format_name:stream=start_pts,duration_ts,nb_frames,"
    probe = _run_media_tool([
        "ffprobe", "-v", "error", "-show_data_hash", "sha256",
        *interval_args, "-show_entries", entries + ",".join(_PROBE_FIELDS),
        "-of", "json", str(path),
    ], timeout=_DIRECT_PROBE_TIMEOUT_SECONDS if inspect_direct else 20, read_paths=(path,))
    if probe.returncode != 0:
        raise RuntimeError("incompatible_segments")
    try:
        data = json.loads(probe.stdout)
        streams = data["streams"]
        video = next(stream for stream in streams if stream["codec_type"] == "video")
        audio = next((stream for stream in streams if stream["codec_type"] == "audio"), None)
        width, height = int(video["width"]), int(video["height"])
    except (ValueError, TypeError, KeyError, StopIteration) as exc:
        raise RuntimeError("incompatible_segments") from exc
    if min(width, height) < 2:
        raise RuntimeError("incompatible_segments")
    try:
        duration = float(data.get("format", {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        duration = None
    return ExportClipInput(
        duration, (width, height),
        tuple(video.get(field) for field in (*_TRACK_FIELDS, *_VIDEO_FIELDS)),
        tuple(audio.get(field) for field in (*_TRACK_FIELDS, *_AUDIO_FIELDS)) if audio else None,
        video.get("r_frame_rate") or video.get("avg_frame_rate"),
        inspect_direct and not probe.stderr.strip() and _direct_concat_input(path, data, video, audio),
        video.get("avg_frame_rate"),
        data if not inspect_direct and not probe.stderr else None,
    )


def _direct_concat_input(path: Path, data, video, audio) -> bool:
    # Matroska is the recorder's default. Other containers (for example MP4
    # with an edit list or AAC priming) stay on the established remux path.
    if path.suffix.lower() != ".mkv" or any(char in str(path) for char in "\r\n"):
        return False
    format_info = data.get("format", {})
    streams = data["streams"]
    if (format_info.get("format_name") != "matroska,webm" or len(streams) != (2 if audio else 1)
            or video.get("index") != 0 or video.get("codec_name") != "h264" or video.get("time_base") != "1/1000"
            or (audio and (audio.get("index") != 1 or audio.get("codec_name") != "aac" or audio.get("time_base") != "1/1000"))):
        return False
    try:
        if float(format_info["start_time"]) != 0:
            return False
        packets = data["packets"]
        if len(packets) >= _DIRECT_TAIL_PACKET_LIMIT:
            return False  # We cannot prove the scan reached the end.
        first_video = next(packet for packet in packets if packet["stream_index"] == 0)
        video_start = float(first_video["pts_time"])
        if "K" not in first_video["flags"] or not (0 <= video_start <= 0.05):
            return False
        if float(video["start_pts"]) / 1000 != video_start:
            return False
        if audio:
            first_audio = next(packet for packet in packets if packet["stream_index"] == 1)
            if float(first_audio["pts_time"]) != 0 or int(audio["start_pts"]) != 0:
                return False
        elif video_start != 0:
            return False
        # The demuxer advances each input by its header duration. If the file
        # is missing its final packets or uses a mismatched declared duration,
        # direct concat can create a gap that the remuxed reference would not.
        packet_end = max(float(packet["pts_time"]) + float(packet["duration_time"]) for packet in packets)
        return abs(packet_end - float(format_info["duration"])) <= _DIRECT_TAIL_TOLERANCE
    except (ValueError, TypeError, KeyError, StopIteration):
        return False


def _probe_sources(sources, *, inspect_direct=False) -> dict[Path, ExportClipInput]:
    result = {}
    for source in sources:
        if source.path not in result:
            duration = (source.end_ts - source.start_ts).total_seconds() if inspect_direct else None
            value = result[source.path] = _probe_clip_source(source.path, duration)
            if not value.direct_concat:
                inspect_direct = False  # The whole chain already needs the ordinary path.
    return result


def _probe_clip_inputs(sources: list[ResolvedExportSegment], *, limit_resolution: bool = True,
                       inputs: dict[Path, ExportClipInput] | None = None) -> tuple[tuple[int, int], dict[Path, bool]]:
    inputs = inputs if inputs is not None else _probe_sources(sources)
    width, height = max((item.size for item in inputs.values()), key=lambda shape: shape[0] * shape[1])
    # Only the requested compatible clip is normalized (up to 1080p); the
    # separately downloadable original Main and Sub are never modified.
    ratio = min(1, 1920 / width, 1080 / height) if limit_resolution else 1
    return ((max(2, int(width * ratio) // 2 * 2), max(2, int(height * ratio) // 2 * 2)),
            {path: item.audio is not None for path, item in inputs.items()})


def _normalize_event_clip_part(source, target, clip_start, clip_end, *, size, has_audio, fixed_fps=True, align_audio=True,
                               output_budget=None, common_frame_rate=None):
    offset = (clip_start - source.start_ts).total_seconds()
    duration = (clip_end - clip_start).total_seconds()
    width, height = size
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-y", "-filter_threads", "1", "-threads", "2",
        "-ss", f"{offset:.6f}", "-i", str(source.path),
    ]
    if not has_audio and align_audio:
        args.extend(["-f", "lavfi", "-i", "anullsrc=sample_rate=48000:channel_layout=mono"])
    # Keep native timestamps for ordinary cuts. Mixed recorder parts retain
    # the common frame rate used for seamless Sub/Main exports.
    frame_rate = "25" if fixed_fps else common_frame_rate
    rate_filter = f",fps={frame_rate}" if frame_rate else ""
    args.extend([
        "-t", f"{duration:.6f}", "-map", "0:v:0",
        "-vf", f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
               f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1{rate_filter},format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "2",
    ])
    if fixed_fps:
        args.extend(["-maxrate", str(MIXED_VIDEO_ENCODE_RATE), "-bufsize", str(MIXED_VIDEO_ENCODE_RATE * 2)])
    if has_audio or align_audio:
        args.extend(["-map", "0:a:0" if has_audio else "1:a:0",
                     "-af", "aresample=48000:async=1:first_pts=0,apad", "-c:a", "aac", "-ar", "48000"])
        if align_audio:
            args.extend(["-ac", "1" if fixed_fps else "2"])
    args.extend([*_mux_size_option(output_budget), str(target)])
    result = _run_media_tool(args, timeout=max(GENERATION_TIMEOUT_SECONDS, math.ceil(duration * 8 + 30)),
                             read_paths=(source.path,), output_file=target, output_budget=output_budget)
    _check_written_media(result, target, output_budget)


def _inspect_output(output: Path, *, verified: VerifiedArchiveOutput | None = None) -> tuple[int, float]:
    root = _export_root()
    try:
        output.resolve().relative_to(root)
    except ValueError as exc:
        raise RuntimeError("output_validation_failed") from exc
    info = output.stat()
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("output_validation_failed")
    if verified is not None and _file_version(info) != _file_version(verified.info):
        raise RuntimeError("output_validation_failed")
    size = info.st_size
    if size <= 0:
        raise RuntimeError("output_validation_failed")
    duration = _ffprobe_duration(output)
    if duration is None or not math.isfinite(duration) or duration <= 0:
        raise RuntimeError("output_validation_failed")
    if verified is not None and _file_version(output.stat()) != _file_version(verified.info):
        raise RuntimeError("output_validation_failed")
    return size, duration


def _validate_output(job: ArchiveExportJob, output: Path, *, plan=None) -> tuple[int, float]:
    size, duration = _inspect_output(output)
    expected = plan.covered_duration if plan else (job.end_ts - job.start_ts).total_seconds()
    tolerance = plan.duration_tolerance if plan else OUTPUT_DURATION_TOLERANCE_SECONDS
    # Muxers round video and audio duration to their frame/packet clocks.
    # Do not allow several seconds of leakage just because the clip is long.
    if expected <= 0 or abs(duration - expected) > tolerance:
        raise RuntimeError("output_validation_failed")
    return size, duration


def _concat_tracks_compatible(inputs) -> bool:
    inputs = tuple(inputs)
    if len(inputs) <= 1:
        return True
    reference = inputs[0]
    for track in (reference.video, reference.audio):
        if track is None:
            continue
        codec, time_base, _, extradata_hash = track[:len(_TRACK_FIELDS)]
        if not codec or not time_base:
            return False
        if codec in {"h264", "hevc", "av1", "aac", "opus", "vorbis", "mpeg4"} and not extradata_hash:
            return False
    return all((item.video, item.audio) == (reference.video, reference.audio) for item in inputs[1:])


def _common_clip_frame_rate(inputs) -> str | None:
    rates = []
    for item in inputs:
        try:
            rate = Fraction(item.frame_rate)
        except (TypeError, ValueError, ZeroDivisionError):
            continue
        if 0 < rate <= 120:
            rates.append(rate)
    return str(max(rates)) if rates else None


def _can_copy_whole_sources(sources, plan, *, inputs=None) -> bool:
    selected = []
    for index, clip_start, clip_end in plan:
        source = sources[index]
        if clip_start != source.start_ts or clip_end != source.end_ts:
            return False
        selected.append(source)
    inputs = inputs if inputs is not None else _probe_sources(selected)
    return (_concat_tracks_compatible(inputs.values())
            and all(inputs[source.path].duration is not None
                    and abs(inputs[source.path].duration - (source.end_ts - source.start_ts).total_seconds()) <= 0.01
                    for source in selected))


def _continuous_edge_cut(sources, parts):
    """Only head/tail trimming of a physically and logically contiguous chain."""
    if not 2 <= len(sources) <= _SINGLE_PASS_TRIM_MAX_SOURCES:
        return False
    if parts[0][1] == sources[0].start_ts and parts[-1][2] == sources[-1].end_ts:
        return False
    if (len({source.path for source in sources}) != len(sources)
            or len({source.segment.stream_type for source in sources}) != 1):
        return False
    for index, (source, (_, start, end)) in enumerate(zip(sources, parts, strict=True)):
        if source.path.suffix.lower() != ".mkv" or "\n" in str(source.path) or "\r" in str(source.path):
            return False
        if index and (source.start_ts != sources[index - 1].end_ts or start != source.start_ts):
            return False
        if index < len(sources) - 1 and end != source.end_ts:
            return False
    return True


def _render_plan(sources, job):
    parts = tuple(_checked_coverage_plan(job, [(source.start_ts, source.end_ts) for source in sources]))
    selected = [sources[index] for index, _, _ in parts]
    mixed = _needs_buffered_clip_normalization(selected)
    inspect_direct = (not mixed and len(parts) > 1 and (_continuous_edge_cut(selected, parts) or all(
        source.path.suffix.lower() == ".mkv" and start == source.start_ts and end == source.end_ts
        for source, (_, start, end) in zip(selected, parts)
    )))
    inputs = _probe_sources(selected, inspect_direct=inspect_direct)
    compatible = _concat_tracks_compatible(inputs.values())
    normalize = mixed or not _can_copy_whole_sources(sources, parts, inputs=inputs)
    frame_rate = _common_clip_frame_rate(inputs.values()) if not mixed and not compatible else None
    return ExportRenderPlan(parts, mixed, normalize, inputs, frame_rate)


def _try_direct_concat(job, plan, clip_sources, output, concat_file, root):
    if (plan.normalize or len(clip_sources) < 2
            or len(clip_sources) > EXPORT_RENDER_BATCH
            or not all(plan.inputs[source.path].direct_concat for source in clip_sources)):
        return None
    try:
        _concat_segments([source.path for source in clip_sources], output, concat_file,
                         output_budget=_export_write_budget(root), direct=True)
        return _validate_output(job, output, plan=plan)
    except subprocess.TimeoutExpired:
        pass
    except RuntimeError as exc:
        if str(exc) not in {"output_validation_failed", "incompatible_segments"}:
            raise
    except OSError as exc:
        if exc.errno != errno.E2BIG:
            raise
    # A demuxer/muxer refusal or changed timing never publishes the fast
    # candidate. Fall back to the unchanged per-source remux and validation.
    output.unlink(missing_ok=True)
    concat_file.unlink(missing_ok=True)
    return None


def _try_render_edge_cut(job, plan, sources, output, concat_file, root):
    if (not plan.normalize or plan.mixed or not _continuous_edge_cut(sources, plan.parts)
            or not _concat_tracks_compatible(plan.inputs.values())
            or len({item.frame_rate for item in plan.inputs.values()}) != 1):
        return None
    # Reuse the bounded packet proof for every source (keyframe, first PTS,
    # actual tail and compatible track headers), including the trimmed edges.
    for source in sources:
        item = plan.inputs[source.path]
        if (not item.direct_concat or not item.frame_rate or item.duration is None
                or abs(item.duration - (source.end_ts - source.start_ts).total_seconds()) > _DIRECT_TAIL_TOLERANCE):
            return None
    lines = ["ffconcat version 1.0"]
    for source in sources:
        path = str(source.path).replace("'", "'\\''")
        lines.extend((f"file '{path}'", f"duration {(source.end_ts - source.start_ts).total_seconds():.6f}"))
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    budget = _export_write_budget(root) - len(payload)
    if budget <= 0:
        raise RuntimeError("insufficient_export_space")
    concat_file.write_bytes(payload)
    offset = (plan.parts[0][1] - sources[0].start_ts).total_seconds()
    duration = plan.covered_duration
    (width, height), audio = _probe_clip_inputs(sources, limit_resolution=False, inputs=plan.inputs)
    # Decode and encode once. We never use packet-copy at an interior cut:
    # that can disclose content from before the selected start keyframe.
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-xerror", "-y",
        "-filter_threads", "1", "-threads", "2",
        "-f", "concat", "-safe", "0", "-protocol_whitelist", "file",
        # A video-only first GOP may have no seek target after its first
        # keyframe. Decode that prefix and cut on the presentation clock.
        "-i", str(concat_file), "-ss", f"{offset:.6f}", "-t", f"{duration:.6f}",
        "-map", "0:v:0", "-vf",
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "2",
    ]
    if audio[sources[0].path]:
        args += ["-map", "0:a:0", "-af", "aresample=48000:async=1:first_pts=0,apad",
                 "-c:a", "aac", "-ar", "48000", "-ac", "2"]
    args.extend([*_mux_size_option(budget), str(output)])
    try:
        rendered = _run_media_tool(
            args, timeout=max(GENERATION_TIMEOUT_SECONDS, math.ceil(duration * 8 + 30)),
            read_paths=(concat_file, *(source.path for source in sources)), output_file=output, output_budget=budget,
        )
        _check_written_media(rendered, output, budget)
        if rendered.stderr.strip():
            raise RuntimeError("output_validation_failed")
        validated = _validate_output(job, output, plan=plan)
        if abs(validated[1] - duration) > OUTPUT_DURATION_TOLERANCE_SECONDS:
            raise RuntimeError("output_validation_failed")
        return validated
    except subprocess.TimeoutExpired:
        pass
    except RuntimeError as exc:
        if str(exc) not in {"output_validation_failed", "incompatible_segments"}:
            raise
    except OSError as exc:
        if exc.errno != errno.E2BIG:
            raise
    output.unlink(missing_ok=True)
    concat_file.unlink(missing_ok=True)
    return None


def _v2_output_path(root, export_id):
    path = root / EXPORT_OUTPUT_DIR / f"stage11_clip_v2_{export_id}.mkv"
    checked = _safe_child(root, EXPORT_OUTPUT_DIR, path.name)
    if checked.name != path.name or path.is_symlink():
        raise RuntimeError("export_path_outside_root")
    return checked


def _render_receipt_path(job, output):
    return output.with_suffix(".render.json") if output.name == f"stage11_clip_v2_{job.id}.mkv" else None


def _render_receipt(job, sources, plan, size, duration, checksum):
    return {
        "version": RENDER_RECEIPT_VERSION, "job_id": job.id,
        "bytes": size, "duration": duration, "sha256": checksum,
        "tolerance": plan.duration_tolerance, "mode": "encode" if plan.normalize else "copy",
        "parts": [[sources[index].segment.id, start.isoformat(), end.isoformat()]
                  for index, start, end in plan.parts],
        "source_segments": [_manifest_segment_metadata(job, source.segment) for source in sources],
    }


def _verified_render_metadata(job, receipt_path, size, checksum, *, coverage=None, ctx=None):
    if (not job.internal_checksum or receipt_path.is_symlink() or not receipt_path.is_file()
            or receipt_path.stat().st_size > RENDER_RECEIPT_MAX_BYTES):
        raise RuntimeError("output_validation_failed")
    with receipt_path.open("rb") as source:
        payload = source.read(RENDER_RECEIPT_MAX_BYTES + 1)
    if len(payload) > RENDER_RECEIPT_MAX_BYTES:
        raise RuntimeError("output_validation_failed")
    receipt = json.loads(payload)
    if (not isinstance(receipt, dict) or receipt.get("version") not in (
            LEGACY_RENDER_RECEIPT_VERSION, SOURCE_SNAPSHOT_RECEIPT_VERSION, RENDER_RECEIPT_VERSION)
            or receipt.get("job_id") != job.id or receipt.get("bytes") != size
            or receipt.get("sha256") != checksum):
        raise RuntimeError("output_validation_failed")
    parts, duration, tolerance = receipt["parts"], float(receipt["duration"]), float(receipt["tolerance"])
    if not parts or len(parts) > MAX_SOURCE_SEGMENTS or not math.isfinite(duration) or not math.isfinite(tolerance):
        raise RuntimeError("output_validation_failed")
    allowed_ids = set(job.source_segment_ids or ())
    previous = job.start_ts
    covered = 0.0
    used_ids = set()
    intervals = [] if coverage is not None and receipt["version"] == RENDER_RECEIPT_VERSION else None
    for segment_id, left, right in parts:
        start, end = datetime.fromisoformat(left), datetime.fromisoformat(right)
        if segment_id not in allowed_ids or not previous <= start < end <= job.end_ts:
            raise RuntimeError("output_validation_failed")
        covered += (end - start).total_seconds()
        previous = end
        used_ids.add(segment_id)
        if intervals is not None:
            intervals.append((start, end))
    if duration <= 0 or tolerance <= 0 or abs(duration - covered) > tolerance:
        raise RuntimeError("output_validation_failed")
    if receipt["version"] == LEGACY_RENDER_RECEIPT_VERSION:
        return duration, None

    rows = receipt["source_segments"]
    if (not isinstance(rows, list) or not 0 < len(rows) <= MAX_SOURCE_SEGMENTS
            or any(not isinstance(row, dict) or row.keys() != _SOURCE_SNAPSHOT_FIELDS
                   or type(row["id"]) is not int or type(row["camera_id"]) is not int
                   or row["camera_id"] <= 0 for row in rows)):
        raise RuntimeError("output_validation_failed")
    row_ids = {row["id"] for row in rows}
    camera_ids = {row["camera_id"] for row in rows}
    if (len(row_ids) != len(rows) or not used_ids <= row_ids <= allowed_ids or len(camera_ids) != 1
            or (job.camera_id is not None and job.camera_id not in camera_ids)):
        raise RuntimeError("output_validation_failed")
    if intervals is not None:
        coverage.update(_manifest_coverage(job, intervals, ctx))
    return duration, rows


def _assert_sources_unchanged(sources: list[ResolvedExportSegment]) -> None:
    for source in sources:
        _render_checkpoint()
        info = source.path.stat()
        if (info.st_size != source.source_size or info.st_mtime_ns != source.source_mtime_ns
                or (source.source_version is not None and _file_version(info) != source.source_version)):
            raise RuntimeError("source_mutated")


def _copy_timeout(size_bytes: int) -> int:
    return EXPORT_PROGRESS_TIMEOUT_SECONDS


def _export_write_budget(root: Path) -> int:
    # A CRF encode has no minimum bitrate. Bound each real write instead of
    # refusing it based on an estimated maximum. Free space before concat
    # already accounts for the parts that must remain on disk during the mux.
    budget = shutil.disk_usage(root).free - EXPORT_FREE_SPACE_RESERVE_BYTES - EXPORT_MUX_HEADROOM_BYTES
    if budget <= 0:
        raise RuntimeError("insufficient_export_space")
    return budget


def _mux_size_option(budget) -> list[str]:
    return ["-fs", str(budget)] if budget is not None else []


def _check_written_media(result, path: Path, budget: int | None) -> None:
    written = path.stat().st_size if path.is_file() else 0
    stderr = str(getattr(result, "stderr", "")).lower() if result.returncode else ""
    file_limit_signal = getattr(signal, "SIGXFSZ", None)
    exceeded_file_limit = budget is not None and file_limit_signal is not None and result.returncode == -file_limit_signal
    if ((budget is not None and written >= budget)
            or exceeded_file_limit or "file too large" in stderr or "no space left on device" in stderr):
        raise RuntimeError("insufficient_export_space")
    if result.returncode != 0 or written <= 0:
        raise RuntimeError("incompatible_segments")


def _generation_required(job: ArchiveExportJob | None, resume_interrupted: bool, background: bool = False) -> bool:
    if job is None:
        raise _safe_error(404, "Export job not found")
    existing_output = _path_from_internal(job.internal_output_path)
    if job.format_hint == PORTABLE_FORMAT and not background and job.status != EXPORT_STATUS_DONE:
        raise _safe_error(409, "Package export must run in the background queue")
    status = decoded_status(job.status)
    if job.status == EXPORT_STATUS_DONE and existing_output and existing_output.is_file():
        return False
    if job.status == EXPORT_STATUS_EXPIRED:
        raise _safe_error(409, "Export job is expired")
    if job.status == EXPORT_STATUS_RUNNING and not resume_interrupted:
        raise _safe_error(409, "Export job is already generating")
    if status not in ({EXPORT_STATUS_SCHEDULED} if background else {EXPORT_STATUS_QUEUED, EXPORT_STATUS_RUNNING}):
        raise _safe_error(409, "Export job status does not allow generation")
    return True


def _reclaim_interrupted_parts(root: Path, temp_root: Path, job: ArchiveExportJob) -> None:
    if not temp_root.is_dir():
        return
    # Already under the per-job lease. Do not touch source recordings or a
    # different export, including one that is also waiting for this volume.
    for stale in temp_root.iterdir():
        if stale.name.startswith(f"stage11_stage2_{job.id}_") and stale.is_dir() and not stale.is_symlink():
            _safe_child(root, EXPORT_TEMP_DIR, stale.name)
            shutil.rmtree(stale)


def _render_checkpoint(percent=None):
    if monitor := _RENDER_CONTROL.get():
        monitor.check(percent)


def _concat_batched(parts, output, directory, root, *, consume=False):
    paths = list(parts)
    serial = 0
    while True:
        next_level = []
        for start in range(0, len(paths), EXPORT_RENDER_BATCH):
            chunk = paths[start:start + EXPORT_RENDER_BATCH]
            serial += 1
            target = output if len(paths) <= EXPORT_RENDER_BATCH else directory / f"batch_{serial}.mkv"
            _concat_segments(chunk, target, directory / "bounded_concat.txt", output_budget=_export_write_budget(root))
            if consume:
                for source in chunk:
                    source.unlink()
            next_level.append(target)
        if next_level == [output]:
            return
        paths, consume = next_level, True


def _manifest_coverage(job, intervals, ctx):
    recorded, episodes, gaps = _coverage_details(job.start_ts, job.end_ts, intervals, ctx=ctx)
    return {"recorded_seconds": recorded, "episodes": episodes, "gaps": gaps,
            "requested_start_local": storage_utc_to_system(job.start_ts, ctx).isoformat(),
            "requested_end_local": storage_utc_to_system(job.end_ts, ctx).isoformat()}


def _add_episode_chapters(staged, episodes, directory, root):
    if len(episodes) < 2:
        return
    metadata, muxed = directory / "chapters.txt", directory / "chapters.mkv"
    with metadata.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(";FFMETADATA1\n")
        for episode in episodes:
            start = round(episode["output_start_seconds"] * 1000)
            end = round(episode["output_end_seconds"] * 1000)
            if end > start:
                label = episode.get("start_local", episode["start_utc"])
                handle.write(f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={start}\nEND={end}\ntitle={label}\n")
    budget = _export_write_budget(root)
    result = _run_media_tool(["ffmpeg", "-hide_banner", "-loglevel", "error", "-xerror", "-y", "-i", str(staged),
                              "-f", "ffmetadata", "-i", str(metadata), "-map", "0:v:0", "-map", "0:a?",
                              "-map_chapters", "1", "-c", "copy", *_mux_size_option(budget), str(muxed)],
                             read_paths=(staged, metadata), output_file=muxed, output_budget=budget)
    _check_written_media(result, muxed, budget)
    os.replace(muxed, staged)


def _render_camera_clip(job, sources, plan, temp_dir, root, ctx):
    """Produce a private validated MKV, independent of how it will be published."""
    staged_output = _safe_child(temp_dir, "result.mkv")
    concat_file = _safe_child(temp_dir, "concat.txt")
    clip_sources = [sources[index] for index, _, _ in plan.parts]
    _render_checkpoint(15)
    validated = _try_direct_concat(job, plan, clip_sources, staged_output, concat_file, root)
    if validated is None:
        validated = _try_render_edge_cut(job, plan, clip_sources, staged_output, concat_file, root)
    if validated is None:
        part_paths = [temp_dir / f"part_{index:03d}.mkv" for index, _ in enumerate(plan.parts)]
        if plan.normalize:
            dimensions, audio = _probe_clip_inputs(clip_sources, limit_resolution=plan.mixed, inputs=plan.inputs)
        for index, ((source_index, clip_start, clip_end), part_path) in enumerate(zip(plan.parts, part_paths)):
            _render_checkpoint(15 + int(index * 70 / len(plan.parts)))
            available = _export_write_budget(root)
            source = sources[source_index]
            if plan.normalize:
                _normalize_event_clip_part(source, part_path, clip_start, clip_end, size=dimensions,
                                            has_audio=audio[source.path], fixed_fps=plan.mixed,
                                            align_audio=len(plan.parts) > 1, output_budget=available,
                                            common_frame_rate=plan.common_frame_rate)
            else:
                _trim_segment(source=source, job=job, target=part_path, clip_start=clip_start, clip_end=clip_end,
                              output_budget=available)
        if len(part_paths) == 1:
            os.replace(part_paths[0], staged_output)
        else:
            _concat_batched(part_paths, staged_output, temp_dir, root, consume=True)

    _render_checkpoint(87)
    coverage = _manifest_coverage(job, ((left, right) for _, left, right in plan.parts), ctx)
    if len(coverage["episodes"]) > 1:
        # A longer container duration must never conceal a truncated stream.
        if validated is None:
            _validate_output(job, staged_output, plan=plan)
        _add_episode_chapters(staged_output, coverage["episodes"], temp_dir, root)
        validated = None
    if shutil.disk_usage(root).free < EXPORT_FREE_SPACE_RESERVE_BYTES:
        raise RuntimeError("insufficient_export_space")
    size, duration = validated if validated is not None else _validate_output(job, staged_output, plan=plan)
    _assert_sources_unchanged(sources)
    checksum = _sha256(staged_output)
    return staged_output, size, duration, checksum, coverage


def generate_archive_export_job(
    db: Session,
    *,
    export_id: str,
    actor: User,
    request=None,
    resume_interrupted: bool = False,
    monitor=None,
) -> ArchiveExportJob:
    lock = _generation_lock(export_id)
    if not lock.acquire(blocking=False):
        raise _safe_error(409, "Export job is already generating")
    with ExitStack() as leases:
        leases.callback(lock.release)
        job = get_export_job(db, export_id)
        if not _generation_required(job, resume_interrupted, monitor is not None):
            return job

        # No DB connections are held while waiting for a different render.
        # Recheck the job after admission; it may have changed in that time.
        db.rollback()
        root = _export_root()
        leases.enter_context(_export_volume_write_lease(root))
        leases.enter_context(_generation_database_lease(db, export_id))
        job = get_export_job(db, export_id)
        if not _generation_required(job, resume_interrupted, monitor is not None):
            return job
        if monitor is not None:
            # Compare-and-set before expensive work. A queued cancel cannot
            # be undone by this process, even on a separate API connection.
            model = type(job)
            claimed = db.query(model).filter(model.id == export_id,
                model.status == job_status(job, EXPORT_STATUS_SCHEDULED)).update({
                    model.status: job_status(job, EXPORT_STATUS_RENDERING), model.updated_at: _utcnow_naive(),
                }, synchronize_session=False)
            db.commit()
            if not claimed:
                return job
            db.refresh(job)
            leases.callback(_RENDER_CONTROL.reset, _RENDER_CONTROL.set(monitor))

        if job.package_items is not None:
            if monitor is None:
                raise _safe_error(409, "Package export must run in the background queue")
            from app.services.archive_export_packages import generate_export_package
            return generate_export_package(db, job, actor, root)

        output_path: Path | None = None
        receipt_path: Path | None = None
        temp_dir: Path | None = None
        manifest_path: Path | None = None
        published = False
        try:
            temp_root = _safe_child(root, EXPORT_TEMP_DIR)
            if job.status == EXPORT_STATUS_RUNNING:
                _reclaim_interrupted_parts(root, temp_root, job)
            _export_write_budget(root)
            sources = revalidate_job_sources(db, job)
            _render_checkpoint(5)
            plan = _render_plan(sources, job)
            now = _utcnow_naive()
            if monitor is None:
                job.status = EXPORT_STATUS_RUNNING
                job.progress_percent = 10
            job.error_code = None
            job.sanitized_error_message = None
            job.updated_at = now
            db.add(job)
            db.commit()
            db.refresh(job)

            create_event(
                db=db,
                actor=actor,
                category="archive",
                event_type="archive_export_generation_started",
                severity="info",
                message_ru="Archive export generation started",
                message_en="Archive export generation started",
                target_type="archive_export_job",
                target_id=job.id,
                target_name=job.camera_label_snapshot,
                metadata={"export_job_id": job.id, "camera_id": job.camera_id, "source_segment_count": len(sources), "status": job.status},
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )

            output_dir = _safe_child(root, EXPORT_OUTPUT_DIR)
            output_dir.mkdir(parents=True, exist_ok=True)
            temp_dir = _safe_child(root, EXPORT_TEMP_DIR, f"stage11_stage2_{job.id}_{uuid.uuid4().hex}")
            temp_dir.mkdir(parents=True, exist_ok=False)
            output_path = _v2_output_path(root, job.id)
            receipt_path = _render_receipt_path(job, output_path)
            ctx = timezone_context(db)
            db.commit()
            staged_output, size, duration, checksum, coverage = _render_camera_clip(job, sources, plan, temp_dir, root, ctx)
            with staged_output.open("rb") as staged:
                os.fsync(staged.fileno())
            receipt = _render_receipt(job, sources, plan, size, duration, checksum)
            payload = json.dumps(receipt, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
            if len(payload) > RENDER_RECEIPT_MAX_BYTES:
                raise RuntimeError("output_validation_failed")
            if len(payload) > shutil.disk_usage(root).free - EXPORT_FREE_SPACE_RESERVE_BYTES:
                raise RuntimeError("insufficient_export_space")
            temporary_receipt = _safe_child(temp_dir, "render.json")
            with temporary_receipt.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            temporary_manifest = None
            if monitor is not None:
                _render_checkpoint(96)
                manifest, manifest_path = _build_manifest(db, job, actor, verified_metadata=(
                    {"artifact_name": output_path.name, "container": "mkv", "size_bytes": size,
                     "duration_seconds": duration, "sha256": checksum}, receipt["source_segments"]),
                    coverage=coverage)
                manifest_payload = _manifest_json_bytes(manifest)
                if len(manifest_payload) > _export_write_budget(root):
                    raise RuntimeError("insufficient_export_space")
                manifest_path.parent.mkdir(parents=True, exist_ok=True)
                temporary_manifest = temp_dir / "manifest.json"
                with temporary_manifest.open("wb") as handle:
                    handle.write(manifest_payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                db.commit()
                _render_checkpoint()
                # This row lock ties a last-moment cancel to publication.
                job = db.query(ArchiveExportJob).filter_by(id=export_id).populate_existing().with_for_update().one()
                if job.status != EXPORT_STATUS_RENDERING:
                    raise RuntimeError("export_cancelled")
            os.replace(temporary_receipt, receipt_path)
            os.replace(staged_output, output_path)
            if temporary_manifest is not None:
                os.replace(temporary_manifest, manifest_path)
            job.status = EXPORT_STATUS_DONE
            job.progress_percent = 100
            job.internal_output_path = _relative_to_export_root(output_path)
            job.internal_checksum = checksum
            job.internal_manifest_path = _relative_to_export_root(manifest_path) if temporary_manifest is not None else None
            job.error_code = None
            job.sanitized_error_message = None
            job.updated_at = _utcnow_naive()
            db.add(job)
            db.commit()
            published = True
            db.refresh(job)

            create_event(
                db=db,
                actor=actor,
                category="archive",
                event_type="archive_export_generation_completed",
                severity="info",
                message_ru="Archive export generation completed",
                message_en="Archive export generation completed",
                target_type="archive_export_job",
                target_id=job.id,
                target_name=job.camera_label_snapshot,
                metadata={
                    "export_job_id": job.id,
                    "camera_id": job.camera_id,
                    "source_segment_count": len(sources),
                    "output_size_bytes": size,
                    "status": job.status,
                },
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )
            return job
        except subprocess.TimeoutExpired:
            if output_path and output_path.exists():
                output_path.unlink(missing_ok=True)
            if receipt_path is not None:
                receipt_path.unlink(missing_ok=True)
            if monitor is not None:
                db.rollback()
                job = db.query(ArchiveExportJob).filter_by(id=export_id).populate_existing().with_for_update().one()
                if job.status == EXPORT_STATUS_CANCELLING:
                    job.status, job.progress_percent, job.updated_at = EXPORT_STATUS_CANCELLED, 0, _utcnow_naive()
                    db.commit()
                    return job
            job = _mark_failed(db, job, "generation_timeout")
            create_event(
                db=db,
                actor=actor,
                category="archive",
                event_type="archive_export_generation_failed",
                severity="warning",
                message_ru="Archive export generation failed",
                message_en="Archive export generation failed",
                target_type="archive_export_job",
                target_id=job.id,
                target_name=job.camera_label_snapshot,
                metadata={"export_job_id": job.id, "camera_id": job.camera_id, "error_code": job.error_code, "status": job.status},
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )
            return job
        except (RuntimeError, ValueError, OSError, HTTPException) as exc:
            if published:
                raise
            error_code = "insufficient_export_space" if isinstance(exc, OSError) and exc.errno == 28 else str(exc) or "generation_failed"
            if error_code == "incompatible_segments" and monitor:
                error_code = "invalid_source_recording"
            if manifest_path is not None:
                manifest_path.unlink(missing_ok=True)
            if error_code not in {
                "source_missing",
                "source_gap_detected",
                "incompatible_segments",
                "generation_timeout",
                "generation_failed",
                "output_validation_failed",
                "source_mutated",
                "insufficient_export_space",
                "invalid_source_recording",
                "export_cancelled",
                "export_interrupted",
            }:
                error_code = "generation_failed"
            if output_path and output_path.exists():
                output_path.unlink(missing_ok=True)
            if receipt_path is not None:
                receipt_path.unlink(missing_ok=True)
            if monitor is not None:
                db.rollback()
                job = db.query(ArchiveExportJob).filter_by(id=export_id).populate_existing().with_for_update().one()
                if job.status == EXPORT_STATUS_CANCELLING:
                    error_code = "export_cancelled"
                if error_code in {"export_cancelled", "export_interrupted"}:
                    job.status = EXPORT_STATUS_CANCELLED if error_code == "export_cancelled" else EXPORT_STATUS_INTERRUPTED
                    job.progress_percent, job.updated_at = 0, _utcnow_naive()
                    db.commit()
                    return job
            job = _mark_failed(db, job, "output_validation_failed" if error_code == "source_mutated" else error_code)
            create_event(
                db=db,
                actor=actor,
                category="archive",
                event_type="archive_export_generation_failed",
                severity="warning",
                message_ru="Archive export generation failed",
                message_en="Archive export generation failed",
                target_type="archive_export_job",
                target_id=job.id,
                target_name=job.camera_label_snapshot,
                metadata={"export_job_id": job.id, "camera_id": job.camera_id, "error_code": job.error_code, "status": job.status},
                ip_address=request_ip(request),
                user_agent=request_user_agent(request),
            )
            return job
        finally:
            if temp_dir and temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)


@contextmanager
def _open_verified_output(job: ArchiveExportJob):
    if job.status == EXPORT_STATUS_EXPIRED:
        raise _safe_error(409, "expired_job")
    if job.status != EXPORT_STATUS_DONE:
        raise _safe_error(409, "invalid_job_status")
    try:
        output_path = _path_from_internal(job.internal_output_path)
    except RuntimeError as exc:
        raise _safe_error(409, "output_invalid") from exc
    if not output_path:
        raise _safe_error(409, "output_missing")
    with ExitStack() as stack:
        try:
            handle = stack.enter_context(_open_export_file(output_path))
            info = os.fstat(handle.fileno())
            checksum = _verified_file_checksum(handle, info, job.internal_checksum)
            verified = VerifiedArchiveOutput(output_path, handle, info, checksum)
            verified.assert_unchanged()
        except (OSError, ValueError) as exc:
            raise _safe_error(409, "output_invalid") from exc
        if job.internal_checksum and checksum != job.internal_checksum:
            raise _safe_error(409, "checksum_mismatch")
        yield verified, stack


def _manifest_output_metadata(
    db: Session, job: ArchiveExportJob, verified: VerifiedArchiveOutput | None = None, *, coverage=None,
) -> tuple[Path, dict[str, Any], list[dict[str, Any]] | None]:
    if verified is None:
        with _open_verified_output(job) as (opened, _):
            return _manifest_output_metadata(db, job, opened, coverage=coverage)
    output_path, checksum = verified.path, verified.checksum
    source_snapshot = None
    try:
        receipt_path = _render_receipt_path(job, output_path)
        if receipt_path is not None:
            size = verified.info.st_size
            if coverage is None:
                duration, source_snapshot = _verified_render_metadata(job, receipt_path, size, checksum)
            else:
                duration, source_snapshot = _verified_render_metadata(job, receipt_path, size, checksum,
                    coverage=coverage, ctx=timezone_context(db))
        else:
            # A published earlier rendition keeps its producer's contract.
            # The checksum/manifests still protect the original bytes.
            size, duration = _inspect_output(output_path, verified=verified)
            if not job.internal_checksum:
                requested = (job.end_ts - job.start_ts).total_seconds()
                if requested <= 0 or abs(duration - requested) > max(5, requested * 0.5):
                    raise RuntimeError("output_validation_failed")
        verified.assert_unchanged()
    except (RuntimeError, OSError, TypeError, ValueError, KeyError) as exc:
        raise _safe_error(409, "output_invalid") from exc
    if not job.internal_checksum:
        job.internal_checksum = checksum
        job.updated_at = _utcnow_naive()
        db.add(job)
        db.commit()
        db.refresh(job)
    return output_path, {
        "artifact_name": output_path.name,
        "container": output_path.suffix.lstrip(".").lower() or None,
        "size_bytes": size,
        "duration_seconds": duration,
        "sha256": checksum,
    }, source_snapshot


def _manifest_segment_metadata(job: ArchiveExportJob, segment: RecordingSegment) -> dict[str, Any]:
    overlap_start = max(job.start_ts, segment.started_at) if segment.started_at else None
    ended = _segment_end(segment)
    overlap_end = min(job.end_ts, ended) if ended else None
    overlap_duration = None
    if overlap_start and overlap_end and overlap_end > overlap_start:
        overlap_duration = int((overlap_end - overlap_start).total_seconds())
    return {
        "id": segment.id,
        "camera_id": segment.camera_id,
        "started_at": _iso(segment.started_at),
        "ended_at": _iso(ended),
        "duration_sec": segment.duration_sec,
        "size_bytes": segment.size_bytes,
        "stream_type": _safe_text(segment.stream_type, max_length=50),
        "container": _safe_text(segment.container_format, max_length=32),
        "mime_type": _safe_text(segment.mime_type, max_length=100),
        "extension": _safe_text(segment.file_extension, max_length=16),
        "checksum": _safe_text(segment.checksum, max_length=128),
        "overlap_start": _iso(overlap_start),
        "overlap_end": _iso(overlap_end),
        "overlap_duration_seconds": overlap_duration,
    }


def _source_manifest_rows(db: Session, job: ArchiveExportJob) -> list[dict[str, Any]]:
    ids = {int(value) for value in (job.source_segment_ids or []) if str(value).isdigit()}
    rows = list(_source_id_batches(finalized_export_segments_query(db).filter(RecordingSegment.camera_id == job.camera_id), ids))
    missing_ids = ids - {row.id for row in rows}
    if missing_ids:
        # Already-rendered legacy jobs had no source snapshot. Ordinary archive
        # removal retains the finalized row's metadata without keeping its file.
        rows.extend(_source_id_batches(db.query(RecordingSegment).filter(
            RecordingSegment.camera_id == job.camera_id,
            RecordingSegment.ownership == OWNERSHIP_KM_VMS, RecordingSegment.source == RECORDER_SOURCE,
            RecordingSegment.status == "deleted", RecordingSegment.deleted_at.is_not(None),
            RecordingSegment.finalized_at.is_not(None), RecordingSegment.deleted_at >= job.created_at,
        ), missing_ids))
        if len(rows) != len(ids):
            raise _safe_error(409, "source_metadata_unavailable")
    rows.sort(key=lambda row: (row.started_at, row.id))
    return [_manifest_segment_metadata(job, segment) for segment in rows]


def _audit_manifest_summary(db: Session, job: ArchiveExportJob) -> dict[str, Any]:
    event_types = (
        "archive_export_requested",
        "archive_export_generation_started",
        "archive_export_generation_completed",
        "archive_export_generation_failed",
        "archive_export_manifest_created",
        "archive_export_manifest_failed",
    )
    rows = (
        db.query(AuditEvent)
        .filter(AuditEvent.category == "archive", AuditEvent.target_id == job.id, AuditEvent.event_type.in_(event_types))
        .order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc())
        .all()
    )
    counts = {event_type: 0 for event_type in event_types}
    references: list[dict[str, Any]] = []
    for row in rows:
        counts[row.event_type] = counts.get(row.event_type, 0) + 1
        references.append({"id": row.id, "event_type": row.event_type, "created_at": _iso(row.created_at)})
    return {"event_counts": counts, "references": references[:50]}


def _build_manifest(db: Session, job: ArchiveExportJob, actor: User | None, *, verified_metadata=None,
                    coverage=None) -> tuple[dict[str, Any], Path]:
    if verified_metadata is None:
        coverage = {}
        _output_path, output, source_snapshot = _manifest_output_metadata(db, job, coverage=coverage)
    else:
        output, source_snapshot = verified_metadata
    source_segments = source_snapshot if source_snapshot is not None else _source_manifest_rows(db, job)
    actor_row = db.get(User, job.actor_user_id) if job.actor_user_id else None
    now = _utcnow_naive()
    manifest_path = _safe_child(_export_root(), EXPORT_MANIFEST_DIR, f"stage11_manifest_{job.id}.json")
    manifest = {
        "actor": {
            "user_id": getattr(actor_row, "id", None),
            "username": _safe_text(getattr(actor_row, "username", None), max_length=100),
            "role": _safe_text(getattr(actor_row, "role", None), max_length=50),
        },
        "audit": _audit_manifest_summary(db, job),
        "camera": {"id": source_segments[0]["camera_id"] if source_segments else job.camera_id,
                   "label": _safe_text(job.camera_label_snapshot, max_length=255)},
        "diagnostics": {
            "generated_output_validation": "passed",
            "manifest_path_policy": "export_root_relative",
            "read_contract": "protected_manifest_endpoint",
        },
        "export_job": {
            "id": job.id,
            "status": EXPORT_STATUS_DONE,
            "title": _safe_text(job.title, max_length=MAX_TITLE_LENGTH),
            "reason": _safe_text(job.reason, max_length=MAX_NOTE_LENGTH),
            "requested_start_ts": _iso(job.start_ts),
            "requested_end_ts": _iso(job.end_ts),
            "duration_seconds": job.duration_seconds,
            "created_at": _iso(job.created_at),
            "generated_at": _iso(now if verified_metadata is not None else job.updated_at),
            "manifest_created_at": _iso(now),
        },
        "integrity": {
            "generated_clip_sha256": output["sha256"],
            "checksum_algorithm": "sha256",
            "checksum_status": "verified",
            "source_metadata_status": "verified",
        },
        "manifest_type": MANIFEST_TYPE,
        "output": output,
        "product": "KM VMS",
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "source": {
            "source_segment_count": len(source_segments),
            "source_segment_ids": [row["id"] for row in source_segments],
            "segments": source_segments,
            "gap_warnings": job.gap_warnings or [],
        },
        "watermark": {"status": "not_embedded_stage3"},
    }
    if coverage:
        manifest["coverage"] = coverage
    return manifest, manifest_path


def _manifest_json_bytes(manifest: dict[str, Any]) -> bytes:
    text = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    if _manifest_text_has_forbidden(text):
        raise _safe_error(409, "manifest_forbidden_content")
    payload = text.encode("utf-8")
    if len(payload) > RENDER_RECEIPT_MAX_BYTES:
        raise _safe_error(409, "manifest_too_large")
    return payload


def _read_manifest_file(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            data = handle.read(RENDER_RECEIPT_MAX_BYTES + 1)
    except OSError as exc:
        raise _safe_error(409, "manifest_missing") from exc
    if len(data) > RENDER_RECEIPT_MAX_BYTES or data.startswith(b"\xef\xbb\xbf"):
        raise _safe_error(409, "manifest_invalid")
    try:
        text = data.decode("utf-8")
        manifest = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _safe_error(409, "manifest_invalid") from exc
    if not isinstance(manifest, dict) or _manifest_text_has_forbidden(text):
        raise _safe_error(409, "manifest_invalid")
    return manifest


def create_archive_export_manifest(db: Session, *, export_id: str, actor: User, request=None) -> dict[str, Any]:
    lock = _generation_lock(export_id)
    if not lock.acquire(blocking=False):
        raise _safe_error(409, "Export job is already generating")
    try:
        with _generation_database_lease(db, export_id):
            return _create_archive_export_manifest(db, export_id=export_id, actor=actor, request=request)
    finally:
        lock.release()


def _create_archive_export_manifest(db: Session, *, export_id: str, actor: User, request=None) -> dict[str, Any]:
    job = get_export_job(db, export_id)
    if not job:
        raise _safe_error(404, "Export job not found")
    if job.package_items is not None:
        return read_archive_export_manifest(db, export_id=export_id)
    manifest: dict[str, Any] | None = None
    try:
        manifest, manifest_path = _build_manifest(db, job, actor)
        payload = _manifest_json_bytes(manifest)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = _safe_child(manifest_path.parent, f".{manifest_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            temp_path.write_bytes(payload)
            verified = _read_manifest_file(temp_path)
            if verified != manifest:
                raise _safe_error(409, "manifest_write_failed")
            temp_path.replace(manifest_path)
        finally:
            if temp_path.exists():
                temp_path.unlink(missing_ok=True)
        job.internal_manifest_path = _relative_to_export_root(manifest_path)
        job.updated_at = _utcnow_naive()
        db.add(job)
        db.commit()
        db.refresh(job)
        create_event(
            db=db,
            actor=actor,
            category="archive",
            event_type="archive_export_manifest_created",
            severity="info",
            message_ru="Archive export evidence manifest created",
            message_en="Archive export evidence manifest created",
            target_type="archive_export_job",
            target_id=job.id,
            target_name=job.camera_label_snapshot,
            metadata={
                "export_job_id": job.id,
                "camera_id": job.camera_id,
                "source_segment_count": job.source_segment_count,
                "output_size_bytes": manifest["output"]["size_bytes"],
                "clip_checksum": manifest["integrity"]["generated_clip_sha256"],
                "manifest_schema_version": MANIFEST_SCHEMA_VERSION,
                "status": "created",
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        return manifest
    except HTTPException as exc:
        create_event(
            db=db,
            actor=actor,
            category="archive",
            event_type="archive_export_manifest_failed",
            severity="warning",
            message_ru="Archive export evidence manifest failed",
            message_en="Archive export evidence manifest failed",
            target_type="archive_export_job",
            target_id=job.id,
            target_name=job.camera_label_snapshot,
            metadata={"export_job_id": job.id, "camera_id": job.camera_id, "error_code": str(exc.detail), "status": "failed"},
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        raise


def read_archive_export_manifest(db: Session, *, export_id: str) -> dict[str, Any]:
    job = get_export_job(db, export_id)
    if not job:
        raise _safe_error(404, "Export job not found")
    if job.package_items is not None:
        from app.services.archive_export_packages import read_verified_package_manifest
        with _open_verified_output(job) as (verified, _):
            return read_verified_package_manifest(job, verified)
    _output_path, output, _sources = _manifest_output_metadata(db, job)
    return _read_manifest_for_validated_output(job, output)


def _read_manifest_for_validated_output(job: ArchiveExportJob, output: dict[str, Any]) -> dict[str, Any]:
    """Reuse one file verification within a request, never skip integrity checks."""
    try:
        manifest_path = _path_from_internal(job.internal_manifest_path)
    except RuntimeError as exc:
        raise _safe_error(409, "manifest_invalid") from exc
    if not manifest_path or not manifest_path.exists() or not manifest_path.is_file():
        raise _safe_error(409, "manifest_missing")
    manifest = _read_manifest_file(manifest_path)
    manifest_checksum = str((manifest.get("integrity") or {}).get("generated_clip_sha256") or "")
    if manifest_checksum != output["sha256"] or str((manifest.get("output") or {}).get("sha256") or "") != output["sha256"]:
        raise _safe_error(409, "checksum_mismatch")
    if manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION or manifest.get("manifest_type") != MANIFEST_TYPE:
        raise _safe_error(409, "manifest_invalid")
    return manifest


def prepare_archive_export_download(
    db: Session, *, export_id: str, actor: User, request=None,
) -> tuple[VerifiedArchiveOutput, str, str]:
    job = get_export_job(db, export_id)
    if not job:
        raise _safe_error(404, "Export job not found")
    with _open_verified_output(job) as (verified, stack):
        if job.package_items is not None:
            from app.services.archive_export_packages import read_verified_package_manifest
            output = read_verified_package_manifest(job, verified)["output"]
            media_type = "application/zip"
        else:
            _, output, _sources = _manifest_output_metadata(db, job, verified)
            media_type = "video/x-matroska"
            try:
                _read_manifest_for_validated_output(job, output)
            except HTTPException as exc:
                if exc.status_code == 409 and exc.detail == "manifest_missing":
                    raise _safe_error(409, "manifest_not_ready") from exc
                raise

        filename = _safe_download_filename(job, output["container"] or "mkv", timezone_context(db))
        create_event(
            db=db,
            actor=actor,
            category="archive",
            event_type="archive_export_downloaded",
            severity="info",
            message_ru="Archive export downloaded",
            message_en="Archive export downloaded",
            target_type="archive_export_job",
            target_id=job.id,
            target_name=job.camera_label_snapshot,
            metadata={
                "export_job_id": job.id,
                "camera_id": job.camera_id,
                "source_segment_count": job.source_segment_count,
                "output_size_bytes": output["size_bytes"],
                "output_container": output["container"],
                "status": job.status,
            },
            ip_address=request_ip(request),
            user_agent=request_user_agent(request),
        )
        try:
            verified.assert_unchanged()
        except OSError as exc:
            raise _safe_error(409, "output_invalid") from exc
        stack.pop_all()  # The response owns this already validated descriptor.
        return verified, filename, media_type


def prepare_archive_manifest_download(db: Session, *, export_id: str, actor: User, request=None) -> tuple[bytes, str]:
    job = get_export_job(db, export_id)
    if not job:
        raise _safe_error(404, "Export job not found")
    manifest = read_archive_export_manifest(db, export_id=export_id)
    filename = _safe_download_filename(job, "json", timezone_context(db))
    payload = _manifest_json_bytes(manifest)
    return payload, filename


def _cleanup_path_allowed(path: Path) -> bool:
    root = _export_root()
    try:
        relative = path.resolve().relative_to(root)
    except ValueError:
        return False
    return bool(relative.parts and relative.parts[0] in EXPORT_OWNED_DIRS)


def cleanup_archive_export_artifacts(
    db: Session,
    *,
    actor: User,
    dry_run: bool = False,
    limit: int = EXPORT_CLEANUP_MAX_JOBS,
    request=None,
    audit_empty: bool = True,
) -> dict[str, Any]:
    now = _utcnow_naive()
    bounded_limit = max(1, min(int(limit or EXPORT_CLEANUP_MAX_JOBS), EXPORT_CLEANUP_MAX_JOBS))
    index = export_job_index("id", "status", "expires_at", "updated_at", "internal_output_path", "internal_manifest_path")
    jobs = (
        db.query(index.store, index.id)
        .filter(
            index.status != EXPORT_STATUS_DONE,
            index.status.notin_(stored_statuses(EXPORT_STATUS_DELETED, EXPORT_STATUS_SCHEDULED,
                                           EXPORT_STATUS_RENDERING, EXPORT_STATUS_CANCELLING)),
            or_(
                index.status == EXPORT_STATUS_EXPIRED,
                index.expires_at <= now,
            ),
            or_(
                index.status != EXPORT_STATUS_EXPIRED,
                index.internal_output_path.isnot(None),
                index.internal_manifest_path.isnot(None),
            ),
        )
        .order_by(index.updated_at.asc(), index.expires_at.asc(), index.id.asc())
        .limit(bounded_limit)
        .all()
    )

    result = {
        "dry_run": bool(dry_run),
        "jobs_considered": len(jobs),
        "jobs_marked_expired": 0,
        "artifacts_removed": 0,
        "bytes_removed": 0,
        "skipped_unsafe_paths": 0,
        "missing_artifacts": 0,
        "errors": 0,
        "temporary_directories_removed": 0,
    }

    # Fetch concrete objects in bounded batches (not one query per job).
    by_store = {}
    for store, job_id in jobs:
        by_store.setdefault(store, []).append(job_id)
    concrete = {}
    for store, ids in by_store.items():
        model = export_job_model(store)
        for job in db.query(model).filter(model.id.in_(ids)):
            concrete[store, job.id] = job
    for key in jobs:
        job = concrete.get(tuple(key))
        if job is None or decoded_status(job.status) in (EXPORT_STATUS_DONE, EXPORT_STATUS_DELETED, EXPORT_STATUS_SCHEDULED,
                                        EXPORT_STATUS_RENDERING, EXPORT_STATUS_CANCELLING):
            continue
        if archive_export_generation_active(db, job.id):
            continue
        if job.status != EXPORT_STATUS_EXPIRED and job.expires_at and job.expires_at <= now:
            result["jobs_marked_expired"] += 1
            if not dry_run:
                job.status = EXPORT_STATUS_EXPIRED
                job.progress_percent = 100
                job.updated_at = now
        for attr in ("internal_output_path", "internal_manifest_path"):
            internal = getattr(job, attr)
            if not internal:
                continue
            try:
                path = _path_from_internal(internal)
            except RuntimeError:
                result["skipped_unsafe_paths"] += 1
                continue
            if not path or not _cleanup_path_allowed(path):
                result["skipped_unsafe_paths"] += 1
                continue
            if attr == "internal_output_path" and (receipt := _render_receipt_path(job, path)) is not None:
                try:
                    if not dry_run:
                        receipt.unlink(missing_ok=True)
                except OSError:
                    result["errors"] += 1
                    continue
            if not path.exists():
                result["missing_artifacts"] += 1
                if not dry_run:
                    setattr(job, attr, None)
                continue
            if not path.is_file():
                result["skipped_unsafe_paths"] += 1
                continue
            try:
                size = int(path.stat().st_size)
                if not dry_run:
                    path.unlink()
                    setattr(job, attr, None)
                    if attr == "internal_output_path":
                        job.internal_checksum = None
                result["artifacts_removed"] += 1
                result["bytes_removed"] += max(0, size)
            except OSError:
                result["errors"] += 1
        temp_root = _safe_child(_export_root(), EXPORT_TEMP_DIR)
        if not job.internal_output_path and re.fullmatch(r"[A-Za-z0-9_-]+", str(job.id)):
            try:
                orphan = _v2_output_path(_export_root(), job.id)
                if not dry_run:
                    orphan.unlink(missing_ok=True)
                    receipt = _render_receipt_path(job, orphan)
                    if receipt is not None:
                        receipt.unlink(missing_ok=True)
            except (RuntimeError, OSError):
                result["errors"] += 1
        if temp_root.is_dir() and re.fullmatch(r"[A-Za-z0-9_-]+", str(job.id)):
            for entry in list(temp_root.glob(f"stage11_stage2_{job.id}_*"))[:10]:
                if entry.is_dir() and not entry.is_symlink():
                    try:
                        _safe_child(_export_root(), EXPORT_TEMP_DIR, entry.name)
                        if not dry_run:
                            shutil.rmtree(entry)
                        result["temporary_directories_removed"] += 1
                    except (OSError, RuntimeError):
                        result["errors"] += 1
        if not dry_run:
            # Failed/unsafe artifacts rotate behind unattempted work instead
            # of monopolising every bounded cleanup batch.
            job.updated_at = now
            db.add(job)

    if not dry_run:
        db.commit()

    if not jobs and not audit_empty:
        return result
    create_event(
        db=db,
        actor=actor,
        category="archive",
        event_type="archive_export_cleanup_completed" if result["errors"] == 0 else "archive_export_cleanup_failed",
        severity="info" if result["errors"] == 0 else "warning",
        message_ru="Archive export cleanup completed" if result["errors"] == 0 else "Archive export cleanup failed",
        message_en="Archive export cleanup completed" if result["errors"] == 0 else "Archive export cleanup failed",
        target_type="archive_export_cleanup",
        metadata=result,
        ip_address=request_ip(request),
        user_agent=request_user_agent(request),
    )
    return result


def delete_archive_export_job(db: Session, *, export_id: str, actor: User, request=None) -> dict[str, Any]:
    lock = _generation_lock(export_id)
    if not lock.acquire(blocking=False):
        raise _safe_error(409, "Export job is already generating")
    try:
        with _generation_database_lease(db, export_id):
            job = get_export_job(db, export_id)
            if job is None or job.status == EXPORT_STATUS_DELETED:
                return {"deleted": True, "already_deleted": True}
            paths = []
            for internal in (job.internal_output_path, job.internal_manifest_path):
                try:
                    path = _path_from_internal(internal)
                except RuntimeError as exc:
                    raise _safe_error(409, "export_artifact_path_invalid") from exc
                if path is not None:
                    if not _cleanup_path_allowed(path) or job.id not in path.name or path.is_symlink() or (path.exists() and not path.is_file()):
                        raise _safe_error(409, "export_artifact_path_invalid")
                    paths.append(path)
            try:
                for path in paths:
                    receipt = _render_receipt_path(job, path)
                    if receipt is not None:
                        receipt.unlink(missing_ok=True)
                    path.unlink(missing_ok=True)
                temp_root = _safe_child(_export_root(), EXPORT_TEMP_DIR)
                if temp_root.is_dir():
                    for entry in temp_root.iterdir():
                        if entry.name.startswith(f"stage11_stage2_{job.id}_") and entry.is_dir() and not entry.is_symlink():
                            _safe_child(_export_root(), EXPORT_TEMP_DIR, entry.name)
                            shutil.rmtree(entry)
            except OSError as exc:
                raise _safe_error(409, "export_delete_failed") from exc
            job.status = EXPORT_STATUS_DELETED
            job.internal_output_path = None
            job.internal_manifest_path = None
            job.internal_checksum = None
            job.updated_at = _utcnow_naive()
            db.add(job)
            db.commit()
            create_event(db=db, actor=actor, category="archive", event_type="archive_export_deleted", severity="info",
                         message_ru="Клип удалён", message_en="Clip deleted", target_type="archive_export_job",
                         target_id=job.id, target_name=job.camera_label_snapshot,
                         metadata={"export_job_id": job.id, "source_recordings_preserved": True},
                         ip_address=request_ip(request), user_agent=request_user_agent(request))
            return {"deleted": True, "already_deleted": False}
    finally:
        lock.release()


def _display_output_duration(job: ArchiveExportJob, manifest_path: Path | None, output_size: int | None) -> float | None:
    """Reuse measured clip metadata; listing clips must never probe video files."""
    if not manifest_path or output_size is None:
        return None
    try:
        return _cached_output_duration(manifest_path, _file_version(manifest_path.stat()), job.id,
                                       job.internal_checksum, output_size)
    except OSError:
        return None


@lru_cache(maxsize=256)
def _cached_output_duration(manifest_path, version, job_id, checksum, output_size):
    try:
        manifest = _read_manifest_file(manifest_path)
        if _file_version(manifest_path.stat()) != version:
            return None
        output = manifest.get("output") or {}
        if (manifest.get("schema_version") != MANIFEST_SCHEMA_VERSION
                or manifest.get("manifest_type") != MANIFEST_TYPE
                or (manifest.get("export_job") or {}).get("id") != job_id
                or output.get("size_bytes") != output_size
                or not checksum or output.get("sha256") != checksum):
            return None
        duration = output.get("duration_seconds")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)):
            return None
        return float(duration) if math.isfinite(duration) and duration > 0 else None
    except (HTTPException, AttributeError, TypeError, ValueError, OverflowError):
        return None


def serialize_archive_export_job(job: ArchiveExportJob, *, ctx=None) -> dict[str, Any]:
    ctx = ctx or timezone_context(None)
    try:
        output_path = _path_from_internal(job.internal_output_path)
    except RuntimeError:
        output_path = None
    try:
        manifest_path = _path_from_internal(job.internal_manifest_path)
    except RuntimeError:
        manifest_path = None
    output_exists = bool(output_path and output_path.exists() and output_path.is_file())
    manifest_exists = bool(manifest_path and manifest_path.exists() and manifest_path.is_file())
    output_size = int(output_path.stat().st_size) if output_exists and output_path else None
    output_container = output_path.suffix.lstrip(".").lower() if output_exists and output_path else None
    ready = bool(job.status == EXPORT_STATUS_DONE and output_exists)
    local_start = storage_utc_to_system(job.start_ts, ctx)
    local_end = storage_utc_to_system(job.end_ts, ctx)
    payload = {
        "id": job.id,
        "status": public_export_status(job.status),
        "camera": {
            "id": job.camera_id,
            "label": job.camera_label_snapshot,
        },
        "start_ts": local_start.replace(tzinfo=None).isoformat(timespec="seconds") if local_start else None,
        "end_ts": local_end.replace(tzinfo=None).isoformat(timespec="seconds") if local_end else None,
        "start_ts_utc": _iso(job.start_ts),
        "end_ts_utc": _iso(job.end_ts),
        "duration_seconds": job.duration_seconds,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "updated_at": job.updated_at.isoformat() if job.updated_at else None,
        "expires_at": job.expires_at.isoformat() if job.expires_at and job.status != EXPORT_STATUS_DONE else None,
        "retention": "until_deleted" if job.status == EXPORT_STATUS_DONE else "temporary",
        "progress_percent": job.progress_percent,
        "title": job.title,
        "reason": job.reason,
        "format_hint": job.format_hint,
        "source_segment_count": job.source_segment_count,
        "estimated_source_bytes": job.estimated_source_bytes,
        "gap_warnings": job.gap_warnings or [],
        "error_code": job.error_code,
        "error_message": job.sanitized_error_message,
        "has_generated_clip": bool(job.status == EXPORT_STATUS_DONE and output_exists),
        "clip_ready": ready,
        "manifest_ready": bool(ready and manifest_exists),
        "download_ready": bool(ready and manifest_exists),
        "filename": _safe_download_filename(job, output_container or "mkv", ctx) if ready else None,
        "output_container": output_container,
        "output_size_bytes": output_size,
        "output_duration_seconds": _display_output_duration(job, manifest_path, output_size) if ready and job.package_items is None else None,
    }
    if job.package_items is not None:
        from app.services.archive_export_packages import package_summary
        payload["package"] = package_summary(job)
    return payload


def public_export_status(status):
    status = decoded_status(status)
    if status == EXPORT_STATUS_SCHEDULED:
        return EXPORT_STATUS_QUEUED
    if status == EXPORT_STATUS_RENDERING:
        return EXPORT_STATUS_RUNNING
    return status if status in EXPORT_STATUSES else EXPORT_STATUS_FAILED
