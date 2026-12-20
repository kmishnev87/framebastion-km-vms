from __future__ import annotations

import mimetypes
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import and_, func, literal, or_
from sqlalchemy.orm import Session

from app.core.permissions import PERMISSION_VIEW_TIMELINE, user_has_permission
from app.models.camera import Camera
from app.models.recording import RecordingSegment
from app.models.user import User
from app.routers.deps import FORBIDDEN_DETAIL, get_db, require_permission
from app.services.media_tokens import create_media_token, media_token_response, validate_media_token
from app.services.camera_stream_dimensions import read_dimensions
from app.utils.video_stream import stream_archive_file
from app.schemas.camera import DELETED_CAMERA_MARKER_RE
from app.services.archive_timing import indexed_segment_overlap, segment_end_sql, segment_interval as _segment_interval
from app.services.recording_storage import (
    ArchiveReadSnapshot,
    archive_root_for_segment,
    archive_root_runtime_access_state,
    read_root_matches,
    resolve_segment_file_path,
    segment_archive_root_resolution,
    segment_has_resolved_archive_root,
)
from app.services.timezone_contract import (
    TimezoneContext,
    format_storage_utc_iso,
    format_system_iso,
    local_filename_timestamp,
    parse_api_timestamp,
    timezone_context,
    timezone_metadata,
)

router = APIRouter(prefix="/chronology", tags=["chronology"])
MAX_RANGE_CAMERAS = 64
MAX_RANGE_SEGMENTS = 100_000
MAX_RANGE_PROCESSING_SECONDS = 5
MAX_PLAYBACK_BATCH = 16


class PlaybackBatchItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    camera_id: StrictInt = Field(ge=1, le=2_147_483_647)
    playback_ref: str | None = Field(default=None, min_length=1, max_length=128)


class PlaybackBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ts: str = Field(min_length=1, max_length=80)
    items: list[PlaybackBatchItem] = Field(min_length=1, max_length=MAX_PLAYBACK_BATCH)

OWNERSHIP_KM_VMS = "KM VMS"
RECORDER_SOURCE = "recorder"
SEGMENT_STATUS_FINALIZED = "finalized"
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
}


def _resolve_segment_path(segment: RecordingSegment, require_exists: bool = True,
                          *, snapshot: ArchiveReadSnapshot | None = None) -> Path:
    from sqlalchemy.orm import object_session

    db = object_session(segment)
    if db is None:
        raise HTTPException(status_code=500, detail="Recording metadata session unavailable")
    try:
        if snapshot is None:
            root = archive_root_for_segment(db, segment)
            access = archive_root_runtime_access_state(root)
        else:
            root, access = snapshot.root_state(segment)
    except ValueError as exc:
        raise HTTPException(
            status_code=409,
            detail={"error": "recording_archive_root_unresolved", "category": segment_archive_root_resolution(segment)},
        ) from exc
    if access.get("read_access_state") != "available":
        raise HTTPException(status_code=409, detail={"error": "recording_archive_root_unavailable", "problem": access.get("problem")})
    try:
        target = (resolve_segment_file_path(db, segment, require_exists=require_exists) if snapshot is None
                  else snapshot.file_path(segment, root, require_exists=require_exists))
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="Recording file not found")
    except ValueError:
        raise HTTPException(status_code=404, detail="Recording metadata has no file path")
    return target


def _segment_media_metadata(segment: RecordingSegment, file_path: Path) -> dict[str, str | None]:
    extension = (segment.file_extension or file_path.suffix or "").lower()
    if extension and not extension.startswith("."):
        extension = f".{extension}"
    media_type = segment.mime_type
    if not media_type:
        media_type, _ = mimetypes.guess_type(str(file_path))
    return {
        "container_format": segment.container_format or extension.lstrip(".") or None,
        "file_extension": extension or None,
        "mime_type": media_type or "application/octet-stream",
    }


def _safe_download_filename(camera: Camera, segment: RecordingSegment, file_path: Path, ctx: TimezoneContext) -> str:
    name = (segment.camera_name_snapshot or DELETED_CAMERA_MARKER_RE.sub("", str(camera.name or ""))) if camera.deleted_at else camera.name
    raw_camera = str(name or f"camera_{camera.id}")
    camera_label = re.sub(r"[^A-Za-z0-9_-]+", "_", raw_camera).strip("_")[:40]
    camera_label = camera_label or f"camera_{camera.id}"
    stamp = local_filename_timestamp(segment.started_at, ctx)
    extension = (segment.file_extension or file_path.suffix or ".mkv").lower()
    if not extension.startswith("."):
        extension = f".{extension}"
    extension = re.sub(r"[^A-Za-z0-9.]+", "", extension) or ".mkv"
    return f"km-vms-recording-{camera_label}-{stamp}{extension}"


def _parse_ts(raw: str, field_name: str, ctx: TimezoneContext) -> datetime:
    try:
        return parse_api_timestamp(raw, ctx, field_name=field_name)
    except (ValueError, OverflowError):
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}")


@router.get("/resolve-time")
def resolve_chronology_time(
    ts: str = Query(..., min_length=16, max_length=40),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_VIEW_TIMELINE)),
):
    """Interpret a user-entered calendar time once with the server timezone."""
    ctx = timezone_context(db)
    instant = _parse_ts(ts, "timestamp", ctx)
    return {"timestamp_utc": format_storage_utc_iso(instant)}


def _finalized_segments_query(db: Session):
    return db.query(RecordingSegment).filter(
        RecordingSegment.ownership == OWNERSHIP_KM_VMS,
        RecordingSegment.source == RECORDER_SOURCE,
        RecordingSegment.status == SEGMENT_STATUS_FINALIZED,
        RecordingSegment.deleted_at.is_(None),
        RecordingSegment.relative_path.isnot(None),
        or_(
            RecordingSegment.integrity_status.is_(None),
            ~RecordingSegment.integrity_status.in_(PROBLEM_INTEGRITY_STATUSES),
        ),
    )


@router.get("/cameras")
def chronology_cameras(db: Session = Depends(get_db),
                       current_user: User = Depends(require_permission("view_timeline"))):
    """Archive-only catalog; retained cameras must never reappear in Live."""
    return _chronology_catalog(db)


def _chronology_catalog(db):
    # Two branches, one database snapshot. Only retained/deleted cameras need
    # index probes; neither branch ranks or groups the entire recording table.
    segments = (_finalized_segments_query(db).filter(RecordingSegment.camera_id == Camera.id).correlate(Camera)
        .order_by(RecordingSegment.started_at.desc(), RecordingSegment.id.desc()))
    # ORDER BY makes the inventory index useful even for a deleted camera with
    # no recordings (LIMIT alone can tempt PostgreSQL into a full table scan).
    retained = segments.with_entities(RecordingSegment.id).limit(1).scalar_subquery()
    latest_name = (segments.with_entities(RecordingSegment.camera_name_snapshot)
        .filter(RecordingSegment.camera_name_snapshot.isnot(None), func.length(RecordingSegment.camera_name_snapshot) > 0)
        .limit(1).scalar_subquery())
    live = db.query(Camera, literal(None).label("archive_name")).filter(
        Camera.deleted_at.is_(None), Camera.status != "deleting")
    archived = db.query(Camera, latest_name.label("archive_name")).filter(
        Camera.deleted_at.isnot(None), Camera.status != "deleting", retained.isnot(None))
    cameras = live.union_all(archived).all()
    result = []
    for camera, archive_name in cameras:
        deleted = camera.deleted_at is not None
        name = archive_name or camera.name
        if deleted:
            name = DELETED_CAMERA_MARKER_RE.sub("", str(name or "")) or f"Camera {camera.id}"
        result.append({"id": camera.id, "name": name, "deleted": deleted,
                       "enabled": bool(camera.enabled) and not deleted,
                       "host": "" if deleted else camera.host, "port": None if deleted else camera.port,
                       "status": "deleted" if deleted else camera.status,
                       "stream_dimensions": read_dimensions(camera), "default_record_stream": camera.default_record_stream})
    return sorted(result, key=lambda camera: (camera["deleted"], camera["name"].casefold(), camera["id"]))


def _contains_target(segment: RecordingSegment, target: datetime) -> bool:
    interval = _segment_interval(segment)
    return interval is not None and interval[0] <= target < interval[1]


def _segment_overlap_sql(db: Session, start: datetime, end: datetime, *, point: bool = False):
    """A conservative SQL candidate filter before exact interval comparisons.

    SQLite datetime arithmetic rounds sub-seconds. One second of lower-bound
    slack avoids dropping a duration-only segment; it never broadens playback
    because _contains_target/_clip_segment_to_range still compare exact dates.
    """
    indexed = indexed_segment_overlap(db, start, end, point=point)
    if indexed is not None:
        return indexed
    segment_end = segment_end_sql(db)
    lower = start - timedelta(seconds=1)
    overlaps_lower = (func.julianday(segment_end) >= func.julianday(lower)
                      if db.get_bind().dialect.name == "sqlite" else segment_end >= lower)
    upper = RecordingSegment.started_at <= end if point else RecordingSegment.started_at < end
    return and_(upper, overlaps_lower)


def _point_segments_query(db: Session, camera_id: int, target: datetime):
    return _finalized_segments_query(db).filter(
        RecordingSegment.camera_id == camera_id, _segment_overlap_sql(db, target, target, point=True),
    )


def _covering_segments(db: Session, *, camera_id: int, target: datetime):
    segments = (
        _point_segments_query(db, camera_id, target)
        .order_by(RecordingSegment.started_at.asc(), RecordingSegment.id.asc())
        .yield_per(32)
    )
    for segment in segments:
        if _contains_target(segment, target):
            yield segment


def _segment_covering_timestamp(
    db: Session, *, camera_id: int, target: datetime, require_available: bool = False,
) -> RecordingSegment | None:
    first_error = None
    for segment in _covering_segments(db, camera_id=camera_id, target=target):
        if require_available:
            try:
                _resolve_segment_path(segment)
            except HTTPException as exc:
                if exc.status_code not in {404, 409}:
                    raise
                first_error = first_error or exc
                continue
        return segment
    if first_error is not None:
        raise first_error
    return None


def _download_segment(db: Session, *, camera_id: int, target: datetime,
                      segment_id: int | None, archive_root_id: str | None):
    if segment_id is not None:
        segment = _segment_by_identity(db, segment_id=segment_id,
            archive_root_id=archive_root_id, camera_id=camera_id)
        if not _contains_target(segment, target):
            raise HTTPException(status_code=404, detail="Recording does not cover timestamp")
        return segment
    try:
        return _segment_covering_timestamp(db, camera_id=camera_id, target=target, require_available=True)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=409, detail="Recording source is unavailable") from exc
        raise


def _segment_root_id(segment: RecordingSegment) -> str:
    if not segment_has_resolved_archive_root(segment) or not segment.archive_root_id:
        raise HTTPException(
            status_code=409,
            detail={"error": "recording_archive_root_unresolved", "category": segment_archive_root_resolution(segment)},
        )
    return str(segment.archive_root_id)


def _playback_ref(segment: RecordingSegment) -> str:
    return f"segment:{int(segment.id)}:root:{_segment_root_id(segment)}"


def _segment_by_identity(
    db: Session,
    *,
    segment_id: int | None = None,
    archive_root_id: str | None = None,
    playback_ref: str | None = None,
    camera_id: int | None = None,
    rel_path: str | None = None,
) -> RecordingSegment:
    segment_id = segment_id if isinstance(segment_id, int) and not isinstance(segment_id, bool) else None
    archive_root_id = archive_root_id if isinstance(archive_root_id, str) and archive_root_id else None
    playback_ref = playback_ref if isinstance(playback_ref, str) and playback_ref else None
    camera_id = camera_id if isinstance(camera_id, int) and not isinstance(camera_id, bool) else None
    rel_path = rel_path if isinstance(rel_path, str) and rel_path else None
    if playback_ref:
        match = re.fullmatch(r"segment:([1-9][0-9]{0,9}):root:([A-Za-z0-9_.-]+)", playback_ref)
        if not match:
            raise HTTPException(status_code=400, detail="Invalid playback reference")
        segment_id = int(match.group(1))
        if segment_id > 2_147_483_647:
            raise HTTPException(status_code=400, detail="Invalid playback reference")
        archive_root_id = match.group(2)
    if segment_id is not None:
        segment = _finalized_segments_query(db).filter(RecordingSegment.id == int(segment_id)).first()
        if not segment:
            raise HTTPException(status_code=404, detail="Recording metadata not found")
        segment_root_id = _segment_root_id(segment)
        if archive_root_id and not read_root_matches(db, segment, archive_root_id, segment_root_id):
            raise HTTPException(status_code=404, detail="Recording root mismatch")
        if camera_id is not None and int(segment.camera_id) != int(camera_id):
            raise HTTPException(status_code=404, detail="Recording camera mismatch")
        return segment
    if rel_path and camera_id is not None:
        normalized_path = rel_path.replace("\\", "/").lstrip("/")
        matches = (
            _finalized_segments_query(db)
            .filter(
                RecordingSegment.camera_id == camera_id,
                RecordingSegment.relative_path == normalized_path,
            )
            .order_by(RecordingSegment.started_at.desc(), RecordingSegment.id.desc())
            .limit(2)
            .all()
        )
        if not matches:
            raise HTTPException(status_code=404, detail="Recording metadata not found")
        if len(matches) > 1:
            raise HTTPException(status_code=409, detail={"error": "chronology_path_ambiguous", "rel_path": normalized_path})
        return matches[0]
    raise HTTPException(status_code=400, detail="Playback identity required")


def _clip_segment_to_range(
    segment: RecordingSegment,
    *,
    range_from: datetime,
    range_to: datetime,
) -> tuple[datetime, datetime] | None:
    interval = _segment_interval(segment)
    if not interval:
        return None

    start_dt, end_dt = interval
    if end_dt <= range_from or start_dt >= range_to:
        return None
    return max(start_dt, range_from), min(end_dt, range_to)


def _merge_ranges(ranges: list[tuple[datetime, datetime]], gap_tolerance_sec: int = 2):
    if not ranges:
        return []

    ranges = sorted(ranges, key=lambda x: x[0])
    merged = [ranges[0]]

    for start_dt, end_dt in ranges[1:]:
        last_start, last_end = merged[-1]
        gap = (start_dt - last_end).total_seconds()

        if gap <= gap_tolerance_sec:
            merged[-1] = (last_start, max(last_end, end_dt))
        else:
            merged.append((start_dt, end_dt))

    return merged


@router.get("/playback")
def chronology_playback(
    camera_id: int = Query(...),
    ts: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
    playback_ref: str | None = Query(default=None, min_length=1, max_length=128),
):
    camera = db.query(Camera).filter(Camera.id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Camera not found")

    ctx = timezone_context(db)
    instant = _parse_ts(ts, "timestamp", ctx)
    return _playback_for_camera(db, camera_id, ctx, instant, playback_ref)


def _playback_for_camera(db, camera_id, ctx, instant, playback_ref, *, snapshot=None):
    if isinstance(playback_ref, str):
        # The reference is a selection hint, not a credential. Apply the same
        # camera, root, finalization and permission rules as serving the file.
        segment = _segment_by_identity(db, camera_id=camera_id, playback_ref=playback_ref)
        if not _contains_target(segment, instant):
            raise HTTPException(status_code=404, detail="Recording does not cover timestamp")
        return _resolve_playback(db, camera_id, ctx, instant, segments=(segment,), snapshot=snapshot)
    return _resolve_playback(db, camera_id, ctx, instant, snapshot=snapshot)


@router.post("/playback/batch")
def chronology_playback_batch(payload: PlaybackBatch, response: Response, db: Session = Depends(get_db),
                              current_user: User = Depends(require_permission("view_timeline"))):
    # Same permission and validated source as the existing single-camera read.
    # Nothing can be written, and the file route still revalidates every grant.
    response.headers["Cache-Control"] = "no-store"
    ctx = timezone_context(db)
    instant = _parse_ts(payload.ts, "timestamp", ctx)
    ids = {item.camera_id for item in payload.items}
    present = {row.id for row in db.query(Camera.id).filter(Camera.id.in_(ids))}
    resolved = {}
    results = []
    with ArchiveReadSnapshot(db, group_files=True) as snapshot:
        for item in payload.items:
            key = item.camera_id, item.playback_ref
            if key not in resolved:
                source = {"camera_id": item.camera_id, "has_video": False, "availability_status": "lookup_error"}
                if item.camera_id in present:
                    try:
                        source = _playback_for_camera(db, item.camera_id, ctx, instant, item.playback_ref, snapshot=snapshot)
                    except HTTPException as exc:
                        if exc.status_code not in {400, 404, 409}:
                            raise
                    if source["has_video"]:
                        # Use the resolved segment and archive root, not names or
                        # paths supplied by the client. This grant can only stream.
                        token, expires = create_media_token(user=current_user, scope="chronology", resource={
                            "segment_id": int(source["segment_id"]), "archive_root_id": source["archive_root_id"],
                            "action": "stream",
                        })
                        source.update(media_token_response(token, expires))
                resolved[key] = source
            results.append(resolved[key])
    return {"items": results}


def event_playback(db: Session, camera_id: int, instant: datetime, ctx: TimezoneContext) -> dict:
    """Internal events already use the same UTC scale as the archive."""
    return _resolve_playback(db, camera_id, ctx, instant)


def event_recording_playback(db: Session, camera_id: int, instant: datetime, ctx: TimezoneContext,
                             segment: RecordingSegment) -> dict:
    """Use a finalized segment whose job was already proved for this event."""
    exact = (segment,) if segment.camera_id == camera_id and _contains_target(segment, instant) else ()
    return _resolve_playback(db, camera_id, ctx, instant, segments=exact)


def _resolve_playback(db: Session, camera_id: int, ctx: TimezoneContext, target: datetime, *, segments=None, snapshot=None) -> dict:
    if segments is None:
        segments = _covering_segments(db, camera_id=camera_id, target=target)
    unavailable = None

    for segment in segments:
        interval = _segment_interval(segment)
        if not interval:
            continue

        start_dt, end_dt = interval
        try:
            file_path = _resolve_segment_path(segment) if snapshot is None else _resolve_segment_path(segment, snapshot=snapshot)
        except HTTPException as exc:
            if exc.status_code not in {404, 409}:
                raise
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            if detail.get("error") == "recording_archive_root_unavailable":
                availability_status = "root_unavailable"
            elif detail.get("error") == "recording_archive_root_unresolved":
                availability_status = "root_unresolved"
            else:
                availability_status = "unavailable"
            resolved_root = bool(segment_has_resolved_archive_root(segment) and segment.archive_root_id)
            unavailable = unavailable or {
                "camera_id": camera_id,
                "segment_id": segment.id,
                "archive_root_id": str(segment.archive_root_id) if resolved_root else None,
                "playback_ref": _playback_ref(segment) if resolved_root else None,
                "has_video": False,
                "file_url": None,
                "rel_path": None,
                "offset_sec": 0,
                "availability_status": availability_status,
                "problem": detail.get("problem") or detail.get("category"),
            }
            continue

        rel_path = segment.relative_path.replace("\\", "/").lstrip("/")
        offset_sec = (target - start_dt).total_seconds()
        media_metadata = _segment_media_metadata(segment, file_path)
        return {
            "segment_id": segment.id,
            "archive_root_id": _segment_root_id(segment),
            "playback_ref": _playback_ref(segment),
            "camera_id": camera_id,
            "has_video": True,
            "file_url": f"/api/chronology/file?segment_id={segment.id}&archive_root_id={_segment_root_id(segment)}",
            "rel_path": rel_path,
            "offset_sec": offset_sec,
            "duration_sec": (end_dt - start_dt).total_seconds(),
            "file_start": format_storage_utc_iso(start_dt),
            "file_end": format_storage_utc_iso(end_dt),
            "file_start_system": format_system_iso(start_dt, ctx),
            "file_end_system": format_system_iso(end_dt, ctx),
            "display_timezone": ctx.name,
            "timestamp_display_semantic": "storage_utc_naive",
            "container_format": media_metadata["container_format"],
            "file_extension": media_metadata["file_extension"],
            "mime_type": media_metadata["mime_type"],
        }

    return unavailable or {
        "camera_id": camera_id,
        "has_video": False,
        "file_url": None,
        "rel_path": None,
        "offset_sec": 0,
    }


@router.get("/next-recording")
def next_recording(
    camera_ids: str = Query(..., max_length=4096),
    after: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
):
    return _adjacent_recording(db, camera_ids, after, direction="next")


@router.get("/previous-recording")
def previous_recording(
    camera_ids: str = Query(..., max_length=4096),
    before: str = Query(..., max_length=40),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
):
    return _adjacent_recording(db, camera_ids, before, direction="previous")


def _adjacent_recording(db: Session, camera_ids: str, position: str, *, direction: str):
    try:
        ids = list(dict.fromkeys(int(value.strip()) for value in camera_ids.split(",") if value.strip()))
    except ValueError:
        raise HTTPException(400, "Invalid camera_ids") from None
    if not ids or len(ids) > MAX_RANGE_CAMERAS or min(ids) < 1:
        raise HTTPException(422, "Too many cameras or invalid camera id")
    ctx = timezone_context(db)
    previous = direction == "previous"
    target = _parse_ts(position, "before" if previous else "after", ctx)
    if previous:
        # A file starting between milliseconds is played at the next full millisecond.
        # Exclude that start too when it rounds up to the cursor, so Back cannot get stuck.
        if target == datetime.min:
            return {direction: None}
        boundary = target - timedelta(microseconds=target.microsecond % 1000 or 1000)
        start_filter = RecordingSegment.started_at <= boundary
        sort = (RecordingSegment.started_at.desc(), RecordingSegment.id.desc())
    else:
        start_filter = RecordingSegment.started_at > target
        sort = (RecordingSegment.started_at.asc(), RecordingSegment.id.asc())
    deadline = time.monotonic() + MAX_RANGE_PROCESSING_SECONDS
    snapshot = ArchiveReadSnapshot(db)
    query = (_finalized_segments_query(db)
             .filter(RecordingSegment.camera_id.in_(ids), start_filter)
             .order_by(*sort)
             .limit(MAX_RANGE_SEGMENTS + 1).yield_per(128))
    for index, segment in enumerate(query):
        if index >= MAX_RANGE_SEGMENTS or time.monotonic() > deadline:
            raise HTTPException(422, "Archive lookup is too large; select fewer cameras")
        interval = _segment_interval(segment)
        if not interval or (previous and interval[1] > target):
            continue
        try:
            _resolve_segment_path(segment, snapshot=snapshot)
        except HTTPException as exc:
            if exc.status_code not in {404, 409}:
                raise
            continue
        return {direction: {
            "timestamp_utc": format_storage_utc_iso(segment.started_at),
            "timestamp_system": format_system_iso(segment.started_at, ctx),
        }}
    return {direction: None}


@router.get("/ranges")
def chronology_ranges(
    camera_ids: str = Query(..., description="CSV camera ids, example: 9,10,11"),
    from_ts: str = Query(..., alias="from"),
    to_ts: str = Query(..., alias="to"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
):
    try:
        if len(camera_ids) > 4096:
            raise ValueError("camera_ids too long")
        parsed_ids = list(dict.fromkeys(int(x.strip()) for x in camera_ids.split(",") if x.strip()))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid camera_ids")

    if not parsed_ids:
        raise HTTPException(status_code=400, detail="camera_ids required")
    if len(parsed_ids) > MAX_RANGE_CAMERAS or any(value < 1 for value in parsed_ids):
        raise HTTPException(status_code=422, detail="Too many cameras or invalid camera id")
    ctx = timezone_context(db)
    range_from = _parse_ts(from_ts, "from", ctx)
    range_to = _parse_ts(to_ts, "to", ctx)
    if range_to <= range_from:
        raise HTTPException(status_code=400, detail="to must be greater than from")

    with ArchiveReadSnapshot(db, group_files=True) as snapshot:
        return _read_range_window(db, snapshot, parsed_ids, ctx, range_from, range_to)


def _read_range_window(db: Session, snapshot: ArchiveReadSnapshot, parsed_ids: list[int],
                       ctx: TimezoneContext, range_from: datetime, range_to: datetime) -> dict:
    remaining = MAX_RANGE_SEGMENTS
    deadline = time.monotonic() + MAX_RANGE_PROCESSING_SECONDS
    cameras = db.query(Camera).filter(Camera.id.in_(parsed_ids)).all()
    camera_map = {camera.id: camera for camera in cameras}
    result = {}

    for camera_id in parsed_ids:
        camera = camera_map.get(camera_id)
        if not camera:
            result[str(camera_id)] = {
                "camera_id": camera_id,
                "camera_name": None,
                "ranges": [],
                "coverage_complete": False,
            }
            continue

        segments = (
            _finalized_segments_query(db)
            .filter(
                RecordingSegment.camera_id == camera_id,
                _segment_overlap_sql(db, range_from, range_to),
            )
            .order_by(RecordingSegment.started_at.asc(), RecordingSegment.id.asc())
            .limit(remaining + 1)
            .yield_per(128)
        )

        clipped = []
        coverage_complete = True
        for segment in segments:
            remaining -= 1
            if remaining < 0 or time.monotonic() > deadline:
                # Never return a silently incomplete archive map. Normal 7-day
                # zoom remains supported; excessive requests must be narrowed.
                raise HTTPException(status_code=422, detail="Archive range is too large; select fewer cameras or a shorter range")
            clipped_segment = _clip_segment_to_range(
                segment,
                range_from=range_from,
                range_to=range_to,
            )
            if clipped_segment is None:
                continue
            try:
                _resolve_segment_path(segment, snapshot=snapshot)
            except HTTPException:
                coverage_complete = False
                continue
            clip_start, clip_end = clipped_segment
            if clip_end > clip_start:
                clipped.append((clip_start, clip_end))

        merged = _merge_ranges(clipped, gap_tolerance_sec=2)
        result[str(camera_id)] = {
            "camera_id": camera_id,
            "camera_name": camera.name,
            "coverage_complete": coverage_complete,
            "ranges": [
                {
                    "start": format_storage_utc_iso(start_dt),
                    "end": format_storage_utc_iso(end_dt),
                    "start_system": format_system_iso(start_dt, ctx),
                    "end_system": format_system_iso(end_dt, ctx),
                    "timestamp_display_semantic": "storage_utc_naive",
                }
                for start_dt, end_dt in merged
            ],
        }

    observed_at = datetime.now(timezone.utc).replace(microsecond=0)
    return {
        "from": format_storage_utc_iso(range_from),
        "to": format_storage_utc_iso(range_to),
        "from_system": format_system_iso(range_from, ctx),
        "to_system": format_system_iso(range_to, ctx),
        "observed_at": format_storage_utc_iso(observed_at),
        "observed_at_system": format_system_iso(observed_at, ctx),
        "timezone": timezone_metadata(ctx),
        "items": result,
    }


@router.get("/download")
def chronology_download_current_recording(
    camera_id: int = Query(...),
    ts: str = Query(...),
    media_token: str | None = Query(default=None),
    db: Session = Depends(get_db, scope="function"),
    request: Request = None,
    segment_id: int | None = None,
    archive_root_id: str | None = None,
):
    camera = db.query(Camera).filter(Camera.id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Recording is unavailable")

    ctx = timezone_context(db)
    target = _parse_ts(ts, "timestamp", ctx)
    if segment_id is None:
        # Legacy timestamp lookup may inspect candidates on disk. Authenticate
        # before that lookup; exact segment/root binding is still checked below.
        validate_media_token(
            db, token=media_token, scope="chronology-download",
            resource={"camera_id": int(camera_id), "action": "download"},
            permission=PERMISSION_VIEW_TIMELINE, request=request, media_area="chronology-download",
        )
    segment = _download_segment(db, camera_id=camera_id, target=target,
        segment_id=segment_id, archive_root_id=archive_root_id)
    if not segment:
        raise HTTPException(status_code=404, detail="Recording is unavailable")
    validate_media_token(
        db,
        token=media_token,
        scope="chronology-download",
        resource=_chronology_download_resource(camera_id, segment),
        permission=PERMISSION_VIEW_TIMELINE,
        request=request,
        media_area="chronology-download",
    )
    try:
        return stream_archive_file(
            db, request, segment, resolve_path=_resolve_segment_path,
            media_type=lambda item, path: _segment_media_metadata(item, path)["mime_type"],
            get_filename=lambda item, path: _safe_download_filename(camera, item, path, ctx),
        )
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=409, detail="Recording source is unavailable") from exc
        raise


@router.post("/download-token")
def issue_chronology_download_token(
    camera_id: int = Query(...),
    ts: str = Query(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
    segment_id: int | None = None,
    archive_root_id: str | None = None,
):
    camera = db.query(Camera).filter(Camera.id == camera_id).first()
    if not camera:
        raise HTTPException(status_code=404, detail="Recording is unavailable")
    ctx = timezone_context(db)
    target = _parse_ts(ts, "timestamp", ctx)
    segment = _download_segment(db, camera_id=camera_id, target=target,
        segment_id=segment_id, archive_root_id=archive_root_id)
    if not segment:
        raise HTTPException(status_code=404, detail="Recording is unavailable")
    try:
        file_path = _resolve_segment_path(segment)
    except HTTPException as exc:
        if exc.status_code == 404:
            raise HTTPException(status_code=409, detail="Recording source is unavailable") from exc
        raise
    token, expires_at = create_media_token(
        user=current_user,
        scope="chronology-download",
        resource=_chronology_download_resource(camera_id, segment),
    )
    response = media_token_response(token, expires_at)
    response.update(
        {
            "camera_id": camera_id,
            "segment_id": segment.id,
            "archive_root_id": _segment_root_id(segment),
            "filename": _safe_download_filename(camera, segment, file_path, ctx),
        }
    )
    return response


def _chronology_media_resource(segment: RecordingSegment, action: str = "stream", *, reference_root=None) -> dict:
    return {
        "segment_id": int(segment.id),
        "archive_root_id": reference_root or _segment_root_id(segment),
        "action": action,
    }


def _chronology_download_resource(camera_id: int, segment: RecordingSegment) -> dict:
    return {
        "camera_id": int(camera_id),
        "segment_id": int(segment.id),
        "archive_root_id": _segment_root_id(segment),
        "action": "download",
    }


@router.post("/media-token")
def issue_chronology_media_token(
    camera_id: int | None = Query(default=None),
    rel_path: str | None = Query(default=None),
    segment_id: int | None = Query(default=None),
    archive_root_id: str | None = Query(default=None),
    playback_ref: str | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission("view_timeline")),
):
    segment = _segment_by_identity(
        db,
        segment_id=segment_id,
        archive_root_id=archive_root_id,
        playback_ref=playback_ref,
        camera_id=camera_id,
        rel_path=rel_path,
    )
    _resolve_segment_path(segment)
    token, expires_at = create_media_token(
        user=current_user,
        scope="chronology",
        resource=_chronology_media_resource(segment, "stream", reference_root=_media_reference_root(
            playback_ref, segment_id, archive_root_id)),
    )
    return media_token_response(token, expires_at)


def _media_reference_root(reference, segment_id, root_id):
    if isinstance(reference, str) and reference:
        return reference.rsplit(":root:", 1)[1]
    if isinstance(segment_id, int) and not isinstance(segment_id, bool) and isinstance(root_id, str):
        return root_id or None
    return None


@router.get("/file")
def chronology_file(
    camera_id: int | None = Query(default=None),
    rel_path: str | None = Query(default=None),
    segment_id: int | None = Query(default=None),
    archive_root_id: str | None = Query(default=None),
    playback_ref: str | None = Query(default=None),
    media_token: str = Query(...),
    browser_window: bool = False,
    db: Session = Depends(get_db, scope="function"),
    request: Request = None,
):
    segment = _segment_by_identity(
        db,
        segment_id=segment_id,
        archive_root_id=archive_root_id,
        playback_ref=playback_ref,
        camera_id=camera_id,
        rel_path=rel_path,
    )
    validate_media_token(
        db,
        token=media_token,
        scope="chronology",
        resource=_chronology_media_resource(segment, "stream", reference_root=_media_reference_root(
            playback_ref, segment_id, archive_root_id)),
        permission=PERMISSION_VIEW_TIMELINE,
        request=request,
        media_area="chronology",
    )

    # A browser can stop reading mid-response once a paused video has buffered
    # enough. Finish open-ended ranges before one tile can keep an HTTP/1.1
    # connection from the rest of the group. Downloads/other clients opt out.
    return stream_archive_file(db, request, segment, resolve_path=_resolve_segment_path,
                               media_type=lambda item, path: _segment_media_metadata(item, path)["mime_type"],
                               open_range_limit=2 * 1024 * 1024 if browser_window else None)
