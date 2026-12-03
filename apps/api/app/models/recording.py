from datetime import datetime

from sqlalchemy import String, Integer, DateTime, BigInteger, Boolean, CheckConstraint, ForeignKey, Index, Text, JSON, case, func, literal_column
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class RecordingJob(Base):
    __tablename__ = "recording_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id", ondelete="CASCADE"), index=True)

    camera_name_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    camera_folder_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    state: Mapped[str] = mapped_column(String(50), index=True)
    source_stream: Mapped[str | None] = mapped_column(String(20), nullable=True)
    input_fingerprint: Mapped[str | None] = mapped_column(String(255), nullable=True)
    recorder_instance_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    ffmpeg_pid: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)

    created_by: Mapped[str] = mapped_column(String(50), default="KM VMS")
    ownership: Mapped[str] = mapped_column(String(50), default="KM VMS", index=True)
    source: Mapped[str] = mapped_column(String(50), default="recorder")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ArchiveRoot(Base):
    __tablename__ = "archive_roots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    label: Mapped[str] = mapped_column(String(255), nullable=False)
    root_path: Mapped[str] = mapped_column(String(1024), nullable=False, unique=True)
    storage_namespace: Mapped[str] = mapped_column(String(255), nullable=False, default="kmvms/recordings")
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    is_readable: Mapped[bool] = mapped_column(Boolean, default=True)
    is_writable: Mapped[bool] = mapped_column(Boolean, default=True)
    is_available: Mapped[bool] = mapped_column(Boolean, default=True)
    problem: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    retired_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    physical_identity: Mapped[str | None] = mapped_column(String(128), index=True, nullable=True)
    retirement_status: Mapped[str | None] = mapped_column(String(50), index=True, nullable=True)
    retirement_problem: Mapped[str | None] = mapped_column(Text, nullable=True)
    retirement_operation_id: Mapped[str | None] = mapped_column(String(96), index=True, nullable=True)
    retirement_cleanup_status: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    retirement_cleanup_result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class RecordingSegment(Base):
    __tablename__ = "recording_segments"
    __table_args__ = (
        Index("ix_recording_segments_camera_status_started_id", "camera_id", "status", "started_at", "id"),
        Index("ix_recording_segments_root_status_started_id", "archive_root_id", "status", "started_at", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    job_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("recording_jobs.id", ondelete="SET NULL"), index=True, nullable=True)
    camera_id: Mapped[int] = mapped_column(ForeignKey("cameras.id", ondelete="CASCADE"), index=True)

    camera_name_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    camera_folder_snapshot: Mapped[str | None] = mapped_column(String(255), nullable=True)
    file_path: Mapped[str] = mapped_column(String(1024), index=True)
    relative_path: Mapped[str | None] = mapped_column(String(1024), index=True, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, index=True, nullable=True)
    duration_sec: Mapped[int] = mapped_column(Integer, default=0)
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    stream_type: Mapped[str] = mapped_column(String(20), default="main")
    status: Mapped[str] = mapped_column(String(50), default="ready", index=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    ownership: Mapped[str] = mapped_column(String(50), default="KM VMS", index=True)
    source: Mapped[str] = mapped_column(String(50), default="recorder")
    archive_root_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("archive_roots.id", ondelete="SET NULL"), index=True, nullable=True)
    archive_root_resolution_status: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    archive_root_resolution_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_root_resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    checksum: Mapped[str | None] = mapped_column(String(128), nullable=True)
    storage_namespace: Mapped[str | None] = mapped_column(String(255), nullable=True)
    container_format: Mapped[str | None] = mapped_column(String(32), nullable=True)
    file_extension: Mapped[str | None] = mapped_column(String(16), nullable=True)
    mime_type: Mapped[str | None] = mapped_column(String(100), nullable=True)
    integrity_status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    integrity_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_integrity_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    file_size_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    media_progress_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    file_mtime: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    content_probe_status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    cleanup_candidate: Mapped[bool | None] = mapped_column(Boolean, default=False, nullable=True)
    cleanup_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    reconciliation_status: Mapped[str | None] = mapped_column(String(100), nullable=True)
    reconciliation_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finalized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deletion_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    deletion_source: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


def postgres_segment_end_expression():
    return case(
        (RecordingSegment.ended_at > RecordingSegment.started_at, RecordingSegment.ended_at),
        (RecordingSegment.duration_sec > literal_column("0"),
         RecordingSegment.started_at + RecordingSegment.duration_sec * literal_column("INTERVAL '1 second'")),
        else_=None,
    )


def postgres_segment_interval_expression():
    # No end/duration means an empty range, not an unbounded one.
    return func.tsrange(
        RecordingSegment.started_at,
        func.coalesce(postgres_segment_end_expression(), RecordingSegment.started_at),
        literal_column("'[)'"),
    )


RECORDING_INTERVAL_INDEX = Index(
    "ix_recording_segments_utc_interval",
    postgres_segment_interval_expression(),
    postgresql_using="gist",
    postgresql_where=RecordingSegment.deleted_at.is_(None),
).ddl_if(dialect="postgresql")


def archive_latest_order():
    return (
        RecordingSegment.finalized_at.desc().nullslast(), RecordingSegment.ended_at.desc().nullslast(),
        RecordingSegment.started_at.desc(), RecordingSegment.id.desc(),
    )


def archive_has_last_segment():
    return RecordingSegment.status != literal_column("'deleted'")


RECORDING_LATEST_INDEX = Index(
    "ix_recording_segments_camera_latest",
    RecordingSegment.camera_id, *archive_latest_order(),
    postgresql_where=archive_has_last_segment(),
).ddl_if(dialect="postgresql")


class _ArchiveExportFields:
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True, nullable=True)
    camera_id: Mapped[int | None] = mapped_column(ForeignKey("cameras.id", ondelete="SET NULL"), index=True, nullable=True)
    camera_label_snapshot: Mapped[str] = mapped_column(String(255), nullable=False)

    start_ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    end_ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    progress_percent: Mapped[int | None] = mapped_column(Integer, default=0, nullable=True)

    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    format_hint: Mapped[str | None] = mapped_column(String(20), nullable=True)

    source_segment_ids: Mapped[list] = mapped_column(JSON, default=list)
    package_items: Mapped[list | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    source_segment_count: Mapped[int] = mapped_column(Integer, default=0)
    estimated_source_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    gap_warnings: Mapped[list] = mapped_column(JSON, default=list)

    error_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    sanitized_error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    internal_output_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    internal_manifest_path: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    internal_checksum: Mapped[str | None] = mapped_column(String(128), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


LEGACY_EXPORT_SINGLE_CHECK = "ck_archive_export_jobs_no_packages"


class ArchiveExportJob(_ArchiveExportFields, Base):
    __tablename__ = "archive_export_jobs"
    __table_args__ = (CheckConstraint("package_items IS NULL", name=LEGACY_EXPORT_SINGLE_CHECK).ddl_if(dialect="postgresql"),)


class ArchiveExportPackageJob(_ArchiveExportFields, Base):
    __tablename__ = "archive_export_package_jobs"
    __table_args__ = (CheckConstraint("package_items IS NOT NULL AND camera_id IS NULL",
                                     name="ck_archive_export_package_jobs_is_package"),)
