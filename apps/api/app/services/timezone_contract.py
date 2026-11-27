from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from app.models.system_settings import SystemSettings

FALLBACK_TIMEZONE = "UTC"


@dataclass(frozen=True)
class TimezoneContext:
    name: str
    zone: ZoneInfo
    fallback_used: bool = False


def utc_now_storage() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def timezone_context(db: Session | None) -> TimezoneContext:
    raw = None
    if db is not None:
        try:
            row = db.query(SystemSettings).order_by(SystemSettings.id.asc()).first()
            raw = row.timezone if row else None
        except Exception:
            raw = None
    name = str(raw or FALLBACK_TIMEZONE).strip() or FALLBACK_TIMEZONE
    try:
        return TimezoneContext(name=name, zone=ZoneInfo(name), fallback_used=False)
    except Exception:
        return TimezoneContext(name=FALLBACK_TIMEZONE, zone=ZoneInfo(FALLBACK_TIMEZONE), fallback_used=True)


def aware_utc_to_storage_naive_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("aware datetime required")
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def storage_naive_utc_to_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc)
    return value.replace(tzinfo=timezone.utc)


def system_local_naive_to_storage_utc(value: datetime, ctx: TimezoneContext) -> datetime:
    if value.tzinfo is not None:
        return aware_utc_to_storage_naive_utc(value)
    local = value.replace(tzinfo=ctx.zone, fold=0)
    return local.astimezone(timezone.utc).replace(tzinfo=None)


def storage_utc_to_system(value: datetime | None, ctx: TimezoneContext) -> datetime | None:
    if value is None:
        return None
    return storage_naive_utc_to_aware_utc(value).astimezone(ctx.zone)


def format_system_iso(value: datetime | None, ctx: TimezoneContext) -> str | None:
    converted = storage_utc_to_system(value, ctx)
    return converted.isoformat() if converted else None


def format_system_display(value: datetime | None, ctx: TimezoneContext) -> str | None:
    converted = storage_utc_to_system(value, ctx)
    return converted.strftime("%d.%m.%Y, %H:%M:%S") if converted else None


def format_storage_utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    converted = storage_naive_utc_to_aware_utc(value)
    return converted.isoformat().replace("+00:00", "Z")


def local_filename_timestamp(value: datetime | None, ctx: TimezoneContext, *, unknown: str = "unknown-time") -> str:
    local = storage_utc_to_system(value, ctx)
    return local.strftime("%Y-%m-%dT%H-%M-%S%z") if local else unknown


def timezone_metadata(ctx: TimezoneContext) -> dict:
    return {
        "id": ctx.name,
        "source": "system_settings.timezone",
        "fallback_used": ctx.fallback_used,
        "storage_semantic": "timestamp_without_time_zone_as_utc_naive",
    }


def timestamp_display_fields(value: datetime | None, ctx: TimezoneContext, field_name: str) -> dict:
    return {
        field_name: format_storage_utc_iso(value),
        f"{field_name}_utc": format_storage_utc_iso(value),
        f"{field_name}_system": format_system_iso(value, ctx),
    }


def parse_api_timestamp(raw: str, ctx: TimezoneContext, *, field_name: str = "timestamp") -> datetime:
    """An explicit offset is authoritative; an unqualified input is local to KM VMS."""
    try:
        text = str(raw).strip()
        value = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except Exception as exc:
        raise ValueError(f"Invalid {field_name}") from exc
    return system_local_naive_to_storage_utc(value, ctx)


def parse_local_date(value: str) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except Exception as exc:
        raise ValueError("Invalid date") from exc


def local_day_storage_bounds(value: date, ctx: TimezoneContext) -> tuple[datetime, datetime]:
    start_local = datetime.combine(value, time.min)
    end_naive = datetime.combine(value + timedelta(days=1), time.min)
    return (
        system_local_naive_to_storage_utc(start_local, ctx),
        system_local_naive_to_storage_utc(end_naive, ctx),
    )


def retention_cutoff_storage(retention_days: int, ctx: TimezoneContext, *, now_utc: datetime | None = None) -> datetime:
    from app.core.camera_limits import retention_days_supported

    if not retention_days_supported(retention_days):
        raise ValueError("retention_days is outside the supported range")
    now = now_utc or utc_now_storage()
    aware_now = storage_naive_utc_to_aware_utc(now)
    local_now = aware_now.astimezone(ctx.zone)
    try:
        cutoff_date = local_now.date() - timedelta(days=retention_days)
        cutoff_local = datetime.combine(cutoff_date, time.min)
        return system_local_naive_to_storage_utc(cutoff_local, ctx)
    except OverflowError as exc:
        raise ValueError("retention calendar boundary is outside the supported range") from exc
