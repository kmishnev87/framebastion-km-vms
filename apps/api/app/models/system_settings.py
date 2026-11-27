from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, JSON, String, false
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base


class SystemSettings(Base):
    __tablename__ = "system_settings"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    system_initialized: Mapped[bool] = mapped_column(Boolean, default=False)
    timezone: Mapped[str] = mapped_column(String(100), default="UTC")
    language: Mapped[str] = mapped_column(String(10), default="ru")
    storage_path: Mapped[str] = mapped_column(String(1024), default="/storage/archive")
    recording_format: Mapped[str] = mapped_column(String(16), default="mkv")
    online_mode: Mapped[str] = mapped_column(String(16), default="stable", server_default="stable", nullable=False)
    event_recording_emergency_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false(), nullable=False)
    group_recording: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    archive_failover_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    recording_format_apply_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    recording_format_requested_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    hardware_preferred_backend: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_free_space_cleanup_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_free_space_acknowledged_terms_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    auto_free_space_acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    auto_free_space_acknowledged_by_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    recording_suspended_by_low_disk: Mapped[bool] = mapped_column(Boolean, default=False)
    low_disk_suspended_physical_volume_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    low_disk_suspended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
