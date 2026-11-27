from pydantic import ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from pathlib import Path


class Settings(BaseSettings):
    app_env: str = "production"
    app_host: str = "0.0.0.0"
    app_port: int = 8000
    cors_allowed_origins: str = ""
    kmvms_tls_proxy_ips: str = ""
    support_report_url: str = "https://xn--80asbicph.xn--p1ai/km-vms-support/v1/reports"

    database_url: str
    jwt_secret: str
    encryption_key: str

    storage_root: str = "/storage/archive"
    kmvms_db_backup_root: str = "/storage/backups/db"
    storage_install_control: str = "/install-control"
    update_control_root: str = "/update-control"
    restore_control_root: str = "/restore-control"
    restore_public_root: str = "/restore-public"
    maintenance_control_root: str = "/maintenance-control"
    kmvms_update_helper_enabled: bool = False
    kmvms_update_source_private: bool = False
    kmvms_update_token_configured: bool = False
    storage_previews: str = "/storage/previews"
    storage_exports: str = "/storage/exports"

    default_live_stream: str = "sub"
    default_record_stream: str = "main"
    live_transcode: bool = False
    live_video_codec: str = "auto"
    live_transcode_profile: str = "stable"
    live_unstable_source_target_fps: int = 20
    live_audio_mode: str = "aac"
    live_hwaccel_mode: str = "auto"
    live_hwaccel_backend: str = "auto"
    live_hwaccel_device: str = "/dev/dri/renderD128"
    live_idle_ttl_seconds: int = 45
    live_viewer_ttl_seconds: int = 60
    live_cleanup_interval_seconds: int = 10
    live_start_timeout_seconds: int = 20
    live_max_concurrent_transcodes: int | None = 0
    automatic_retention_enabled: bool = True
    automatic_retention_interval_seconds: int = 3600
    automatic_retention_max_candidates: int = 25

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        case_sensitive=False,
    )

    @field_validator("live_max_concurrent_transcodes", mode="before")
    @classmethod
    def parse_live_transcode_limit(cls, value):
        if value is None:
            return 0
        if isinstance(value, str) and value.strip().lower() in {"", "0", "none", "null", "unlimited", "off"}:
            return 0
        return value

    @field_validator("jwt_secret", "encryption_key")
    @classmethod
    def validate_security_secret(cls, value: str, info: ValidationInfo) -> str:
        text = str(value or "").strip()
        field_name = info.field_name or "secret"
        weak_values = {
            "generate_with_scripts_install",
            "changeme",
            "change_me",
            "change-me",
            "default",
            "password",
            "secret",
            "none",
            "null",
            "undefined",
            "jwt_secret",
            "encryption_key",
        }
        if not text:
            raise ValueError(f"{field_name} is required")
        if text.lower() in weak_values:
            raise ValueError(f"{field_name} must not use a public placeholder")
        app_env = str((info.data or {}).get("app_env") or "production").strip().lower()
        if app_env not in {"dev", "development", "local", "test"} and len(text) < 32:
            raise ValueError(f"{field_name} must be at least 32 characters in production")
        return text

    def cors_origins(self) -> list[str]:
        raw = str(self.cors_allowed_origins or "").strip()
        if raw:
            return [item.strip() for item in raw.split(",") if item.strip()]
        if str(self.app_env or "").lower() in {"dev", "development", "local", "test"}:
            return [
                "http://localhost:3000",
                "http://127.0.0.1:3000",
                "http://localhost:8088",
                "http://127.0.0.1:8088",
            ]
        return []

    def camera_preview_path(self, camera_id: int) -> Path:
        return Path(self.storage_previews) / "camera-previews" / f"{int(camera_id)}.jpg"

    def camera_preview_url(self, camera_id: int) -> str:
        return f"/previews/camera-previews/{int(camera_id)}.jpg"

    def camera_test_preview_path(self, token: str) -> Path:
        return Path(self.storage_previews) / "camera-tests" / f"{token}.jpg"

    def camera_test_preview_url(self, token: str) -> str:
        return f"/previews/camera-tests/{token}.jpg"


settings = Settings()
