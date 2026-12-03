from __future__ import annotations

import hashlib
import math
import os
import time
import uuid
from dataclasses import dataclass
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import text
from .archive_still_wake import rearm_stills, wake_stills

from .contracts import (
    METADATA_SOURCE_RECORDER, OWNERSHIP_KM_VMS, RECORDER_RECEIPT_CONTRACT_VERSION,
    CAMERA_RETENTION_SIGNAL_TYPE, RECEIPT_FINGERPRINT_CHUNK_BYTES, camera_retention_signal,
    SEGMENT_STATUS_FAILED, SEGMENT_STATUS_FINALIZED,
    SEGMENT_STATUS_WRITING, STORAGE_NAMESPACE,
)
from .segment_recovery import ClosedSegment, inspect_closed_segment, same_file_version
from .segment_repair import ReplacementPublication
from .segment_time import PART_STAMP

def bounded_file_fingerprint(file_path: Path, stat_result: os.stat_result) -> str:
    digest = hashlib.sha256()
    digest.update(f"v1:{int(stat_result.st_size)}:{int(stat_result.st_mtime_ns)}".encode("ascii"))
    with file_path.open("rb") as handle:
        digest.update(handle.read(RECEIPT_FINGERPRINT_CHUNK_BYTES))
        if stat_result.st_size > RECEIPT_FINGERPRINT_CHUNK_BYTES:
            handle.seek(max(0, int(stat_result.st_size) - RECEIPT_FINGERPRINT_CHUNK_BYTES))
            digest.update(handle.read(RECEIPT_FINGERPRINT_CHUNK_BYTES))
    return digest.hexdigest()

def receipt_object_identity(root_id: str, relative_path: str, stat_result: os.stat_result) -> str:
    canonical = ":".join(
        (
            "v1",
            str(root_id),
            str(relative_path),
            str(int(stat_result.st_dev)),
            str(int(stat_result.st_ino)),
        )
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class WritingSample:
    job: Any
    job_id: str
    root_id: str
    relative_path: str
    path: Path
    size: int
    mtime: datetime

    @property
    def key(self) -> tuple[str, str, str]:
        return self.job_id, self.root_id, self.relative_path


@dataclass(frozen=True)
class SegmentAccounting:
    """Own segment + receipt transactions. The orchestrator owns process state."""

    engine: Any
    default_record_stream: str
    media_stall_seconds: int
    storage_relative_path: Callable
    parse_segment_start_time: Callable
    path_format_metadata: Callable
    remember_processed_segment: Callable
    redact_text: Callable
    truncate_error: Callable
    classify_error: Callable
    log_event: Callable
    write_audit_event: Callable

    def create_segment_metadata_if_needed(self, job: Any, file_path: Path) -> None:
        if not job.db_job_id or not job.archive_root_id:
            return
        rel_path = self.storage_relative_path(file_path, root=job.archive_root_path)
        if not rel_path or rel_path in job.segment_baseline_paths:
            return
        if rel_path in job.known_segment_paths:
            return

        try:
            stat = file_path.stat()
        except Exception as exc:
            self.log_event("warning", "metadata_write_failed", camera_id=job.camera_id, camera_name=job.camera_name, path=str(file_path), error=str(exc))
            return

        started_at = self.parse_segment_start_time(file_path)
        media_metadata = self.path_format_metadata(file_path)
        buffered = PART_STAMP.search(file_path.name)
        with self.engine.begin() as conn:
            existing = conn.execute(
                text(
                    """
                    SELECT id, status
                    FROM recording_segments
                    WHERE (job_id = :job_id AND relative_path = :relative_path)
                       OR (
                            relative_path = :relative_path
                            AND archive_root_id = :archive_root_id
                            AND ownership = :ownership
                            AND source = :source
                       )
                    LIMIT 1
                    """
                ),
                {
                    "job_id": job.db_job_id,
                    "relative_path": rel_path,
                    "archive_root_id": job.archive_root_id,
                    "ownership": OWNERSHIP_KM_VMS,
                    "source": METADATA_SOURCE_RECORDER,
                },
            ).first()
            if existing:
                job.known_segment_paths.add(rel_path)
                if getattr(existing, "status", SEGMENT_STATUS_WRITING) != SEGMENT_STATUS_WRITING:
                    self.remember_processed_segment(job, file_path)
                return

            try:
                content_fingerprint = bounded_file_fingerprint(file_path, stat)
            except OSError:
                content_fingerprint = hashlib.sha256(
                    f"unavailable:{int(stat.st_size)}:{int(stat.st_mtime_ns)}".encode("ascii")
                ).hexdigest()
            inserted = conn.execute(
                text(
                    """
                    INSERT INTO recording_segments (
                        job_id,
                        camera_id,
                        camera_name_snapshot,
                        camera_folder_snapshot,
                        file_path,
                        relative_path,
                        started_at,
                        ended_at,
                        duration_sec,
                        size_bytes,
                        stream_type,
                        status,
                        ownership,
                        source,
                        archive_root_id,
                        archive_root_resolution_status,
                        archive_root_resolution_detail,
                        archive_root_resolved_at,
                        storage_namespace,
                        container_format,
                        file_extension,
                        mime_type,
                        integrity_status,
                        file_size_verified_at,
                        media_progress_at,
                        file_mtime,
                        cleanup_candidate,
                        reconciliation_status,
                        created_at,
                        updated_at
                    ) VALUES (
                        :job_id,
                        :camera_id,
                        :camera_name,
                        :camera_folder,
                        :file_path,
                        :relative_path,
                        :started_at,
                        NULL,
                        0,
                        :size_bytes,
                        :stream_type,
                        :status,
                        :ownership,
                        :source,
                        :archive_root_id,
                        :archive_root_resolution_status,
                        NULL,
                        timezone('UTC', NOW()),
                        :storage_namespace,
                        :container_format,
                        :file_extension,
                        :mime_type,
                        :integrity_status,
                        timezone('UTC', NOW()),
                        :media_progress_at,
                        :file_mtime,
                        FALSE,
                        :reconciliation_status,
                        timezone('UTC', NOW()),
                        timezone('UTC', NOW())
                    )
                    RETURNING id
                    """
                ),
                {
                    "job_id": job.db_job_id,
                    "camera_id": job.camera_id,
                    "camera_name": self.redact_text(job.camera_name),
                    "camera_folder": job.folder_name,
                    "file_path": str(file_path),
                    "relative_path": rel_path,
                    "started_at": started_at,
                    "size_bytes": max(int(stat.st_size), 0),
                    "stream_type": buffered.group(1) if buffered else job.source_stream or self.default_record_stream,
                    "status": SEGMENT_STATUS_WRITING,
                    "ownership": OWNERSHIP_KM_VMS,
                    "source": METADATA_SOURCE_RECORDER,
                    "archive_root_id": job.archive_root_id,
                    "archive_root_resolution_status": "resolved",
                    "storage_namespace": STORAGE_NAMESPACE,
                    "container_format": media_metadata["container_format"],
                    "file_extension": media_metadata["file_extension"],
                    "mime_type": media_metadata["mime_type"],
                    "integrity_status": SEGMENT_STATUS_WRITING,
                    "media_progress_at": datetime.utcnow() if stat.st_size > 0 else None,
                    "file_mtime": datetime.fromtimestamp(stat.st_mtime, UTC).replace(tzinfo=None),
                    "reconciliation_status": "pending",
                },
            ).first()
            if inserted is None:
                return
            physical_identity = conn.execute(
                text("SELECT physical_identity FROM archive_roots WHERE id = :root_id"),
                {"root_id": job.archive_root_id},
            ).scalar()
            conn.execute(
                text(
                    """
                    INSERT INTO recorder_file_receipts (
                        id,
                        contract_version,
                        segment_id,
                        job_id,
                        camera_id,
                        root_id,
                        physical_identity,
                        relative_path,
                        state,
                        object_identity,
                        device_id,
                        inode,
                        size_bytes,
                        mtime_ns,
                        content_fingerprint,
                        created_at,
                        updated_at
                    ) VALUES (
                        :id,
                        :contract_version,
                        :segment_id,
                        :job_id,
                        :camera_id,
                        :root_id,
                        :physical_identity,
                        :relative_path,
                        'writing',
                        :object_identity,
                        :device_id,
                        :inode,
                        :size_bytes,
                        :mtime_ns,
                        :content_fingerprint,
                        timezone('UTC', NOW()),
                        timezone('UTC', NOW())
                    )
                    ON CONFLICT (segment_id) DO NOTHING
                    """
                ),
                {
                    "id": str(uuid.uuid4()),
                    "contract_version": RECORDER_RECEIPT_CONTRACT_VERSION,
                    "segment_id": int(inserted.id),
                    "job_id": job.db_job_id,
                    "camera_id": job.camera_id,
                    "root_id": job.archive_root_id,
                    "physical_identity": physical_identity,
                    "relative_path": rel_path,
                    "object_identity": receipt_object_identity(job.archive_root_id, rel_path, stat),
                    "device_id": str(int(stat.st_dev)),
                    "inode": str(int(stat.st_ino)),
                    "size_bytes": max(int(stat.st_size), 0),
                    "mtime_ns": int(stat.st_mtime_ns),
                    "content_fingerprint": content_fingerprint,
                },
            )
        job.known_segment_paths.add(rel_path)
        if stat.st_size > 0:
            job.last_media_progress_at = time.time()
            if job.stable_progress_since is None:
                job.stable_progress_since = job.last_media_progress_at
            job.current_media_size = int(stat.st_size)
            job.current_media_relative_path = rel_path
        self.log_event("info", "segment_detected", camera_id=job.camera_id, camera_name=job.camera_name, db_job_id=job.db_job_id, relative_path=rel_path, size_bytes=stat.st_size)

    def _progress_sample(self, job: Any, file_path: Path) -> WritingSample | None:
        if not job.db_job_id or not job.archive_root_id:
            return None
        relative = self.storage_relative_path(file_path, root=job.archive_root_path)
        if not relative or relative not in job.known_segment_paths:
            return None
        try:
            stat = file_path.stat()
        except OSError:
            return None
        if stat.st_size <= 0:
            return None
        return WritingSample(job, str(job.db_job_id), str(job.archive_root_id), relative, file_path,
                             int(stat.st_size), datetime.fromtimestamp(stat.st_mtime, UTC).replace(tzinfo=None))

    def _commit_writing_samples(self, samples: list[WritingSample]) -> set[tuple[str, str, str]]:
        with self.engine.begin() as conn:
            rows = conn.execute(text("""
                UPDATE recording_segments AS target
                SET size_bytes = sample.size_bytes, file_mtime = sample.file_mtime,
                    file_size_verified_at = timezone('UTC', NOW()),
                    media_progress_at = timezone('UTC', NOW()),
                    updated_at = timezone('UTC', NOW())
                FROM unnest(CAST(:jobs AS text[]), CAST(:roots AS text[]), CAST(:relative AS text[]),
                            CAST(:sizes AS bigint[]), CAST(:times AS timestamp[]))
                     AS sample(job_id, root_id, relative_path, size_bytes, file_mtime)
                WHERE target.job_id = sample.job_id AND target.archive_root_id = sample.root_id
                  AND target.relative_path = sample.relative_path AND target.ownership = :ownership
                  AND target.source = :source AND target.status = :writing
                  AND (target.size_bytes <> sample.size_bytes OR target.file_mtime IS DISTINCT FROM sample.file_mtime)
                RETURNING target.job_id, target.archive_root_id, target.relative_path
            """), {
                "jobs": [s.job_id for s in samples], "roots": [s.root_id for s in samples],
                "relative": [s.relative_path for s in samples], "sizes": [s.size for s in samples],
                "times": [s.mtime for s in samples], "ownership": OWNERSHIP_KM_VMS,
                "source": METADATA_SOURCE_RECORDER, "writing": SEGMENT_STATUS_WRITING,
            }).all()
        return {(str(row[0]), str(row[1]), str(row[2])) for row in rows}

    def _publish_progress(self, samples, changed) -> None:
        now = time.time()
        for sample in samples:
            job = sample.job
            if (sample.key not in changed or (job.db_job_id, job.archive_root_id) != sample.key[:2]
                    or sample.relative_path not in job.known_segment_paths):
                continue
            if job.last_media_progress_at is None or now - job.last_media_progress_at > self.media_stall_seconds:
                job.stable_progress_since = now
            job.last_media_progress_at = now
            job.current_media_size = sample.size
            job.current_media_relative_path = sample.relative_path

    def update_writing_segment_progress(self, job: Any, file_path: Path) -> bool:
        sample = self._progress_sample(job, file_path)
        if sample is None:
            return False
        changed = self._commit_writing_samples([sample])
        self._publish_progress([sample], changed)
        return sample.key in changed

    def batch_writing_progress(self, paths) -> set[tuple[str, Path]]:
        samples_by_key = {}
        for job, path in paths:
            try:
                if sample := self._progress_sample(job, path):
                    samples_by_key[sample.key] = sample
            except Exception as exc:
                self.log_event("warning", "segment_progress_sample_failed",
                               camera_id=job.camera_id, error_type=type(exc).__name__)
        samples = list(samples_by_key.values())
        checked = set()
        for offset in range(0, len(samples), 32):
            part = samples[offset:offset + 32]
            try:
                changed = self._commit_writing_samples(part)
            except Exception:
                # The group has rolled back. A broken row must not suppress
                # confirmed progress for the other writers.
                for sample in part:
                    try:
                        changed = self._commit_writing_samples([sample])
                    except Exception as exc:
                        self.log_event("warning", "segment_progress_batch_item_failed",
                                       camera_id=sample.job.camera_id, error_type=type(exc).__name__)
                        continue
                    self._publish_progress([sample], changed)
                    checked.add((sample.job_id, sample.path))
            else:
                self._publish_progress(part, changed)
                checked.update((sample.job_id, sample.path) for sample in part)
        return checked

    def finalize_segment_path(self, job: Any, file_path: Path, *, verified_stat: os.stat_result | None = None,
                              replacement_path: Path | None = None, interrupted_instance: str | None = None,
                              verified_media: ClosedSegment | None = None) -> bool:
        if not job.db_job_id or not job.archive_root_id:
            return False
        rel_path = self.storage_relative_path(file_path, root=job.archive_root_path)
        if not rel_path or rel_path in job.segment_baseline_paths or rel_path not in job.known_segment_paths:
            return False
        try:
            original = file_path.lstat()
            if verified_stat is not None and not same_file_version(verified_stat, original):
                return False
            media, reason = (verified_media, "probe_ok") if verified_media is not None else inspect_closed_segment(replacement_path or file_path)
            if media is None:
                self.log_event("warning", "segment_finalization_unconfirmed", camera_id=job.camera_id, reason=reason)
                return False
            if replacement_path is None and not same_file_version(original, media.stat):
                return False
            if replacement_path is not None and not same_file_version(media.stat, replacement_path.lstat()):
                return False
            with ReplacementPublication(file_path, replacement_path, original, root=job.archive_root_path) as publication:
                with self.engine.begin() as conn:
                    if replacement_path is not None or interrupted_instance is not None:
                        # Lock the SAME original object/catalog receipt before any rename.
                        owned = conn.execute(text("""
                            SELECT s.id FROM recording_segments s
                            JOIN recorder_file_receipts r ON r.segment_id = s.id
                            JOIN archive_roots a ON a.id = s.archive_root_id
                            WHERE s.job_id = :job AND s.relative_path = :path
                              AND s.archive_root_id = :root AND s.ownership = :ownership
                              AND s.source = :source AND s.deleted_at IS NULL
                              AND (s.status = 'writing' OR
                                   (:restarting AND s.status = 'stale_writing'))
                              AND (NOT :restarting OR EXISTS (
                                  SELECT 1 FROM recording_jobs j WHERE j.id = s.job_id
                                  AND j.recorder_instance_id IS DISTINCT FROM :instance
                                  AND j.state IN ('stopped', 'error', 'disabled')))
                              AND r.state = 'writing' AND r.contract_version = :contract
                              AND r.root_id = :root AND r.relative_path = :path
                              AND r.physical_identity IS NOT DISTINCT FROM a.physical_identity
                              AND r.object_identity = :identity
                              AND r.device_id = :device AND r.inode = :inode
                            FOR UPDATE OF s, r, a
                        """), {"job": job.db_job_id, "path": rel_path, "root": job.archive_root_id,
                               "ownership": OWNERSHIP_KM_VMS, "source": METADATA_SOURCE_RECORDER,
                               "contract": RECORDER_RECEIPT_CONTRACT_VERSION,
                               "identity": receipt_object_identity(job.archive_root_id, rel_path, original),
                               "device": str(original.st_dev), "inode": str(original.st_ino),
                               "restarting": interrupted_instance is not None, "instance": interrupted_instance}).first()
                        if owned is None:
                            return False
                        if interrupted_instance is not None:
                            # Resume only this locked old writer; the transition is
                            # rolled back with the same transaction on any failure.
                            conn.execute(text("""UPDATE recording_segments SET status='writing'
                                WHERE id=:id AND status='stale_writing'"""), {"id": owned.id})
                        if not same_file_version(media.stat, (replacement_path or file_path).lstat()):
                            raise RuntimeError("segment_recovery_file_changed")
                        publication.publish()
                    final_stat = file_path.lstat()
                    if replacement_path is None and not same_file_version(media.stat, final_stat):
                        if interrupted_instance is not None:
                            raise RuntimeError("segment_recovery_file_changed")
                        return False
                    finalized = self._finalize_verified_segment(
                        job, file_path, verified_stat=final_stat, connection=conn,
                        media_duration=media.duration_seconds,
                        replaced_stat=original if replacement_path is not None else None)
                    if replacement_path is not None and not finalized:
                        raise RuntimeError("segment_recovery_publication_refused")
            if finalized:
                self.remember_processed_segment(job, file_path)
                self.log_event("info", "segment_finalized", camera_id=job.camera_id,
                               camera_name=job.camera_name, db_job_id=job.db_job_id,
                               relative_path=rel_path, size_bytes=final_stat.st_size,
                               duration_sec=math.ceil(media.duration_seconds),
                               recovered=replacement_path is not None)
            return finalized
        except OSError:
            return False

    def _finalize_verified_segment(self, job: Any, file_path: Path, *, verified_stat: os.stat_result,
                                   connection: Any, media_duration: float,
                                   replaced_stat: os.stat_result | None = None) -> bool:
        if not job.db_job_id:
            return False
        rel_path = self.storage_relative_path(file_path, root=job.archive_root_path)
        if not rel_path:
            return False
        if rel_path in job.segment_baseline_paths or rel_path not in job.known_segment_paths:
            return False
        try:
            stat = file_path.lstat() if verified_stat is not None else file_path.stat()
            if verified_stat is not None and not same_file_version(verified_stat, stat):
                return False
        except Exception as exc:
            self.mark_segment_failed(job, rel_path, f"segment stat failed: {exc}")
            self.remember_processed_segment(job, file_path)
            return False
        if stat.st_size <= 0:
            self.mark_segment_failed(job, rel_path, "segment file is empty")
            self.remember_processed_segment(job, file_path)
            return False

        started_at = self.parse_segment_start_time(file_path)
        file_mtime = datetime.fromtimestamp(stat.st_mtime, UTC).replace(tzinfo=None)
        ended_at = started_at + timedelta(seconds=media_duration)
        duration_sec = max(math.ceil(media_duration), 1)
        media_metadata = self.path_format_metadata(file_path)
        try:
            final_fingerprint = bounded_file_fingerprint(file_path, stat)
        except OSError:
            if verified_stat is not None:
                return False
            final_fingerprint = hashlib.sha256(
                f"unavailable:{int(stat.st_size)}:{int(stat.st_mtime_ns)}".encode("ascii")
            ).hexdigest()
        if verified_stat is not None and not same_file_version(verified_stat, file_path.lstat()):
            return False
        with nullcontext(connection) as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE recording_segments
                    SET status = :status,
                        ended_at = :ended_at,
                        finalized_at = timezone('UTC', NOW()),
                        duration_sec = :duration_sec,
                        size_bytes = :size_bytes,
                        error_message = NULL,
                        storage_namespace = COALESCE(storage_namespace, :storage_namespace),
                        integrity_status = :integrity_status,
                        integrity_error = NULL,
                        last_integrity_check_at = timezone('UTC', NOW()),
                        file_size_verified_at = timezone('UTC', NOW()),
                        file_mtime = :file_mtime,
                        content_probe_status = :content_probe_status,
                        container_format = :container_format,
                        file_extension = :file_extension,
                        mime_type = :mime_type,
                        cleanup_candidate = FALSE,
                        cleanup_reason = NULL,
                        reconciliation_status = :reconciliation_status,
                        reconciliation_checked_at = timezone('UTC', NOW()),
                        updated_at = timezone('UTC', NOW())
                    WHERE job_id = :job_id
                      AND relative_path = :relative_path
                      AND archive_root_id = :archive_root_id
                      AND ownership = :ownership
                      AND source = :source
                      AND status = :writing
                    RETURNING id, camera_id, started_at
                    """
                ),
                {
                    "job_id": job.db_job_id,
                    "relative_path": rel_path,
                    "archive_root_id": job.archive_root_id,
                    "ownership": OWNERSHIP_KM_VMS,
                    "source": METADATA_SOURCE_RECORDER,
                    "writing": SEGMENT_STATUS_WRITING,
                    "status": SEGMENT_STATUS_FINALIZED,
                    "ended_at": ended_at,
                    "duration_sec": duration_sec,
                    "size_bytes": int(stat.st_size),
                    "storage_namespace": STORAGE_NAMESPACE,
                    "integrity_status": "ok_owned_finalized",
                    "file_mtime": file_mtime,
                    "content_probe_status": "probe_ok" if verified_stat is not None else "stat_ok",
                    "container_format": media_metadata["container_format"],
                    "file_extension": media_metadata["file_extension"],
                    "mime_type": media_metadata["mime_type"],
                    "reconciliation_status": "ok_owned_finalized",
                },
            )
            finalized_row = result.first()
            if finalized_row is not None:
                physical_identity = conn.execute(
                    text("SELECT physical_identity FROM archive_roots WHERE id = :root_id"),
                    {"root_id": job.archive_root_id},
                ).scalar()
                receipt_result = conn.execute(
                    text(
                        """
                        UPDATE recorder_file_receipts
                        SET state = 'finalized',
                            physical_identity = :physical_identity,
                            object_identity = :object_identity,
                            device_id = :device_id,
                            inode = :inode,
                            size_bytes = :size_bytes,
                            mtime_ns = :mtime_ns,
                            content_fingerprint = :content_fingerprint,
                            finalized_at = timezone('UTC', NOW()),
                            updated_at = timezone('UTC', NOW())
                        WHERE segment_id = :segment_id
                          AND contract_version = :contract_version
                          AND root_id = :root_id
                          AND physical_identity IS NOT DISTINCT FROM :physical_identity
                          AND relative_path = :relative_path
                          AND object_identity = :expected_object_identity
                          AND device_id IS NOT DISTINCT FROM :expected_device_id
                          AND inode IS NOT DISTINCT FROM :expected_inode
                          AND state = 'writing'
                        """
                    ),
                    {
                        "physical_identity": physical_identity,
                        "object_identity": receipt_object_identity(job.archive_root_id, rel_path, stat),
                        "device_id": str(int(stat.st_dev)),
                        "inode": str(int(stat.st_ino)),
                        "expected_object_identity": receipt_object_identity(job.archive_root_id, rel_path, replaced_stat or stat),
                        "expected_device_id": str(int((replaced_stat or stat).st_dev)),
                        "expected_inode": str(int((replaced_stat or stat).st_ino)),
                        "size_bytes": int(stat.st_size),
                        "mtime_ns": int(stat.st_mtime_ns),
                        "content_fingerprint": final_fingerprint,
                        "segment_id": int(finalized_row.id),
                        "contract_version": RECORDER_RECEIPT_CONTRACT_VERSION,
                        "root_id": job.archive_root_id,
                        "relative_path": rel_path,
                    },
                )
                if receipt_result.rowcount != 1:
                    raise RuntimeError("recorder_finalization_receipt_mismatch")
                retention_key, retention_scope = camera_retention_signal(finalized_row.camera_id)
                conn.execute(
                    text(
                        """
                        INSERT INTO storage_work_signals (
                            signal_type,
                            scope_key,
                            scope,
                            status,
                            requested_watermark,
                            consumed_watermark,
                            claimed_watermark,
                            owner_token_hash,
                            owner_instance_id,
                            fencing_token,
                            revision,
                            lease_expires_at,
                            heartbeat_at,
                            created_at,
                            updated_at
                        ) VALUES (
                            :signal_type,
                            :scope_key,
                            CAST(:scope AS JSON),
                            'pending',
                            :watermark,
                            0,
                            NULL,
                            NULL,
                            NULL,
                            0,
                            1,
                            NULL,
                            NULL,
                            NOW(),
                            NOW()
                        )
                        ON CONFLICT (signal_type, scope_key) DO UPDATE SET
                            requested_watermark = GREATEST(
                                storage_work_signals.requested_watermark + 1,
                                :watermark
                            ),
                            status = CASE
                                WHEN storage_work_signals.status = 'running' THEN 'running'
                                ELSE 'pending'
                            END,
                            revision = storage_work_signals.revision + 1,
                            updated_at = NOW()
                        """
                    ),
                    {
                        "signal_type": CAMERA_RETENTION_SIGNAL_TYPE,
                        "scope_key": retention_key,
                        "scope": retention_scope,
                        "watermark": int(finalized_row.id),
                    },
                )
                # Scope versions share the segment's commit. The catalog's
                # fencing field tracks the last scoped revision; if a legacy
                # writer moved it, remember that as a broad invalidation.
                conn.execute(text("""
                    INSERT INTO storage_work_signals (
                        signal_type, scope_key, scope, status, requested_watermark,
                        consumed_watermark, fencing_token, revision, heartbeat_at, created_at, updated_at
                    ) VALUES (
                        'recordings_catalog_revision', 'catalog', '{}', 'idle', 1, 0, 1, 1,
                        timezone('UTC', NOW()), timezone('UTC', NOW()), timezone('UTC', NOW())
                    )
                    ON CONFLICT (signal_type, scope_key) DO UPDATE SET
                        revision = storage_work_signals.revision + 1,
                        fencing_token = storage_work_signals.revision + 1,
                        requested_watermark = CASE
                            WHEN storage_work_signals.fencing_token != storage_work_signals.revision
                            THEN storage_work_signals.revision + 1
                            ELSE storage_work_signals.requested_watermark END,
                        heartbeat_at = CASE
                            WHEN storage_work_signals.fencing_token != storage_work_signals.revision
                            THEN timezone('UTC', NOW()) ELSE storage_work_signals.heartbeat_at END,
                        updated_at = timezone('UTC', NOW())
                """))
                # Same fixed-size namespaces as app.models.recordings_catalog.
                camera = int(finalized_row.camera_id)
                day = finalized_row.started_at.date().toordinal()
                keys = sorted((f"camera:{camera % 4096}", f"day:{day % 4096}",
                               f"camera-day:{(camera * 1019 + day) % 65536}"))
                conn.execute(text("""
                    INSERT INTO storage_work_signals (
                        signal_type, scope_key, scope, status, requested_watermark,
                        consumed_watermark, fencing_token, revision, created_at, updated_at
                    )
                    SELECT 'recordings_catalog_revision', key, '{}', 'idle', 0, 0, 0, 1,
                           timezone('UTC', NOW()), timezone('UTC', NOW())
                    FROM unnest(CAST(:scope_keys AS TEXT[])) AS supplied(key)
                    ORDER BY key
                    ON CONFLICT (signal_type, scope_key) DO UPDATE SET
                        revision = storage_work_signals.revision + 1,
                        updated_at = timezone('UTC', NOW())
                """), {"scope_keys": keys})
                photo_wake = rearm_stills(conn, camera, started_at, ended_at)
        if finalized_row is None:
            return False
        if photo_wake:
            wake_stills()
        return True

    def mark_segment_failed(self, job: Any, rel_path: str, error: str) -> None:
        if not job.db_job_id:
            return
        if rel_path in job.segment_baseline_paths or rel_path not in job.known_segment_paths:
            return
        with self.engine.begin() as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE recording_segments
                    SET status = :status,
                        error_message = :error_message,
                        integrity_status = :integrity_status,
                        integrity_error = :error_message,
                        last_integrity_check_at = timezone('UTC', NOW()),
                        cleanup_candidate = FALSE,
                        reconciliation_status = :reconciliation_status,
                        reconciliation_checked_at = timezone('UTC', NOW()),
                        updated_at = timezone('UTC', NOW())
                    WHERE job_id = :job_id
                      AND relative_path = :relative_path
                      AND archive_root_id = :archive_root_id
                      AND ownership = :ownership
                      AND source = :source
                      AND status = :writing
                    """
                ),
                {
                    "job_id": job.db_job_id,
                    "relative_path": rel_path,
                    "archive_root_id": job.archive_root_id,
                    "ownership": OWNERSHIP_KM_VMS,
                    "source": METADATA_SOURCE_RECORDER,
                    "writing": SEGMENT_STATUS_WRITING,
                    "status": SEGMENT_STATUS_FAILED,
                    "error_message": self.truncate_error(self.redact_text(error)),
                    "integrity_status": "partial_file",
                    "reconciliation_status": "partial_file",
                },
            )
        if result.rowcount <= 0:
            return
        self.log_event("warning", "segment_failed", camera_id=job.camera_id, camera_name=job.camera_name, db_job_id=job.db_job_id, relative_path=rel_path, error=error)
        self.write_audit_event(
            event_type="segment_failed",
            severity="warning",
            message=f"Recorder segment failed for camera {job.camera_name}",
            camera_id=job.camera_id,
            camera_name=job.camera_name,
            metadata={"job_id": job.db_job_id, "error_type": self.classify_error(error), "segment_name": Path(rel_path).name},
        )
