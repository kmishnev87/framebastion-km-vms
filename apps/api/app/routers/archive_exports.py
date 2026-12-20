from __future__ import annotations

from datetime import datetime
from secrets import token_hex
from typing import Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy.orm import Session
from starlette.datastructures import MutableHeaders

from app.core.permissions import PERMISSION_EXPORT_RECORDINGS
from app.db.session import get_db
from app.models.user import User
from app.routers.deps import require_permission
from app.services.timezone_contract import timezone_context
from app.services.archive_exports import (
    ALLOWED_FORMAT_HINTS,
    EXPORT_STATUSES,
    MAX_ESTIMATED_SOURCE_BYTES,
    MAX_EXPORT_DURATION_SECONDS,
    MAX_SOURCE_SEGMENTS,
    VerifiedArchiveOutput,
    cleanup_archive_export_artifacts,
    create_archive_export_job,
    create_archive_export_manifest,
    delete_archive_export_job,
    generate_archive_export_job,
    prepare_archive_export_download,
    prepare_archive_manifest_download,
    read_archive_export_manifest,
    serialize_archive_export_job,
    archive_export_generation_active,
    preview_archive_export, public_export_status,
)
from app.services import archive_export_queue as queue
from app.services.archive_export_storage import export_job_index, get_export_job
from app.services.archive_export_state import decoded_status, stored_statuses
from app.services.archive_export_packages import MAX_PACKAGE_CAMERAS, create_export_package, preview_export_package
from app.services.media_tokens import create_media_token, media_token_response, validate_media_token

router = APIRouter(prefix="/archive/exports", tags=["archive-exports"])


class _VerifiedArchiveFileResponse(FileResponse):
    """Keep Starlette range/validator semantics, but never re-open a pathname."""

    # One bounded chunk per in-flight response. Fewer thread hops and fstats
    # for long downloads, with no change to inode or Range validation.
    chunk_size = 512 * 1024

    def __init__(self, verified: VerifiedArchiveOutput, *, filename: str, media_type: str, headers=None):
        self.verified = verified
        try:
            super().__init__(verified.path, media_type=media_type, filename=filename,
                             headers=headers, stat_result=verified.info)
        except BaseException:
            verified.close()
            raise

    async def __call__(self, scope, receive, send):
        try:
            try:
                await anyio.to_thread.run_sync(self.verified.assert_unchanged)
            except OSError:
                await Response('{"detail":"output_invalid"}', status_code=409, media_type="application/json")(scope, receive, send)
                return

            async with anyio.create_task_group() as group:
                async def close_on_disconnect():
                    while (await receive())["type"] != "http.disconnect":
                        pass
                    group.cancel_scope.cancel()

                group.start_soon(close_on_disconnect)
                # Path-send is deliberately ignored: the server must use the
                # same already verified handle throughout the response.
                await super().__call__(scope, receive, send)
                group.cancel_scope.cancel()
        finally:
            self.verified.close()

    def _read_exact(self, offset: int, length: int) -> bytes:
        self.verified.file.seek(offset)
        chunk = self.verified.file.read(length)
        self.verified.assert_unchanged()
        if len(chunk) != length:
            raise OSError("Verified export was truncated")
        return chunk

    async def _send_bytes(self, send, start, end, *, final):
        while start < end:
            chunk = await anyio.to_thread.run_sync(self._read_exact, start, min(self.chunk_size, end - start))
            start += len(chunk)
            await send({"type": "http.response.body", "body": chunk, "more_body": not final or start < end})
        if final and end == 0:
            await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def _handle_simple(self, send, send_header_only, send_pathsend):
        await send({"type": "http.response.start", "status": self.status_code, "headers": self.raw_headers})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            await self._send_bytes(send, 0, self.verified.info.st_size, final=True)

    async def _handle_single_range(self, send, start, end, file_size, send_header_only):
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        headers["content-length"] = str(end - start)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
        else:
            await self._send_bytes(send, start, end, final=True)

    async def _handle_multiple_ranges(self, send, ranges, file_size, send_header_only):
        boundary = token_hex(13)
        content_length, header_generator = self.generate_multipart(ranges, boundary, file_size, self.headers["content-type"])
        headers = MutableHeaders(raw=list(self.raw_headers))
        headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        headers["content-length"] = str(content_length)
        await send({"type": "http.response.start", "status": 206, "headers": headers.raw})
        if send_header_only:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        for start, end in ranges:
            await send({"type": "http.response.body", "body": header_generator(start, end), "more_body": True})
            await self._send_bytes(send, start, end, final=False)
            await send({"type": "http.response.body", "body": b"\r\n", "more_body": True})
        await send({"type": "http.response.body", "body": f"--{boundary}--".encode("ascii"), "more_body": False})


class ArchiveExportCreateRequest(BaseModel):
    camera_id: int
    start_ts: datetime
    end_ts: datetime
    title: str | None = None
    reason: str | None = None
    note: str | None = None
    format_hint: str | None = None
    background: bool = False
    request_id: UUID | None = None

    class Config:
        extra = "forbid"


class ArchiveExportCleanupRequest(BaseModel):
    dry_run: bool = False
    limit: int = 100


class ArchivePackagePreviewRequest(BaseModel):
    camera_ids: list[StrictInt] = Field(min_length=2, max_length=MAX_PACKAGE_CAMERAS)
    start_ts: datetime
    end_ts: datetime

    class Config:
        extra = "forbid"


class ArchivePackageCreateRequest(ArchivePackagePreviewRequest):
    request_id: UUID | None = None
    title: str | None = None
    reason: str | None = None
    # Accepted from previous clients; the NAS always creates the same new ZIP.
    mode: Literal["clips", "chronology"] | None = Field(default=None, deprecated=True)

    class Config:
        extra = "forbid"


def _job_response(job, current_user, ctx):
    mine = job.actor_user_id == current_user.id
    phase = decoded_status(job.status)
    return {**serialize_archive_export_job(job, ctx=ctx),
            "can_cancel": mine and phase in ("queued", "scheduled", "rendering"),
            "can_retry": mine and phase in queue.RETRYABLE}


@router.get("/preview")
def preview_export(camera_id: int, start_ts: datetime, end_ts: datetime,
                   db: Session = Depends(get_db),
                   current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    return preview_archive_export(db, camera_id, start_ts, end_ts)


@router.get("/activity")
def export_activity(ids: str = Query(max_length=1184), db: Session = Depends(get_db),
                    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    try:
        requested = {str(UUID(value)) for value in ids.split(",")}
    except ValueError:
        raise HTTPException(422, "Invalid export identifiers") from None
    index = export_job_index("id", "status", "progress_percent", "internal_manifest_path", "package_items", "actor_user_id")
    rows = db.query(index.id, index.status, index.progress_percent, index.internal_manifest_path,
                    index.package_items.is_not(None)).filter(index.id.in_(requested), index.actor_user_id == current_user.id).all()
    return {"items": [{"id": job_id, "status": public_export_status(status), "progress_percent": progress,
                       "download_ready": status == "done" and bool(manifest), "is_package": is_package}
                      for job_id, status, progress, manifest, is_package in rows]}


@router.post("/package/preview")
def preview_package(payload: ArchivePackagePreviewRequest, db: Session = Depends(get_db),
                    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    return preview_export_package(db, payload.camera_ids, payload.start_ts, payload.end_ts)


@router.post("/package")
def start_package(payload: ArchivePackageCreateRequest, request: Request, db: Session = Depends(get_db),
                  current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    job = create_export_package(db, actor=current_user, camera_ids=payload.camera_ids, start_ts=payload.start_ts,
        end_ts=payload.end_ts, request_id=payload.request_id, title=payload.title, reason=payload.reason,
        request=request)
    queue.wake_export_worker()
    return _job_response(job, current_user, timezone_context(db))


@router.post("")
def create_export(
    payload: ArchiveExportCreateRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    job = create_archive_export_job(
        db,
        actor=current_user,
        camera_id=payload.camera_id,
        start_ts=payload.start_ts,
        end_ts=payload.end_ts,
        title=payload.title,
        reason=payload.reason,
        note=payload.note,
        format_hint=payload.format_hint,
        background=payload.background,
        request_id=payload.request_id,
        request=request,
    )
    if payload.background:
        queue.wake_export_worker()
    return _job_response(job, current_user, timezone_context(db))


@router.get("")
def list_exports(
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    saved_only: bool = Query(default=False),
    include_packages: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    index = export_job_index()
    query = db.query(*index)
    if not include_packages:
        query = query.filter(index.package_items.is_(None))
    if saved_only:
        query = query.filter(index.status.in_(stored_statuses("done", "queued", "scheduled", "running", "rendering",
                                                        "cancelling", "cancelled", "failed", "interrupted")))
    if status:
        normalized = status.strip().lower()
        if normalized not in EXPORT_STATUSES:
            raise HTTPException(status_code=422, detail="Invalid export status")
        choices = {"queued": ("queued", "scheduled"), "running": ("running", "rendering")}.get(normalized, (normalized,))
        query = query.filter(index.status.in_(stored_statuses(*choices)))
    total = query.count()
    jobs = query.order_by(index.created_at.desc(), index.id.asc()).offset(offset).limit(limit).all()
    ctx = timezone_context(db)
    return {"items": [_job_response(job, current_user, ctx) for job in jobs], "total": total,
            "offset": offset, "limit": limit, "has_more": offset + len(jobs) < total}


@router.get("/limits")
def get_export_limits(
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    return {
        "max_duration_seconds": MAX_EXPORT_DURATION_SECONDS,
        "max_source_segments": MAX_SOURCE_SEGMENTS,
        "max_estimated_source_bytes": MAX_ESTIMATED_SOURCE_BYTES,
        "format_hints": sorted(ALLOWED_FORMAT_HINTS),
        "background_queue": True,
        "package_exports": True,
        "portable_timeline_exports": True,
    }


@router.post("/cleanup")
def cleanup_exports(
    payload: ArchiveExportCleanupRequest,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    return cleanup_archive_export_artifacts(
        db,
        actor=current_user,
        dry_run=payload.dry_run,
        limit=payload.limit,
        request=request,
    )


@router.get("/{export_id}")
def get_export(
    export_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    job = get_export_job(db, export_id)
    if not job:
        raise HTTPException(status_code=404, detail="Export job not found")
    return {**_job_response(job, current_user, timezone_context(db)), "can_resume": job.status == "running" and not archive_export_generation_active(db, job.id)}


@router.post("/{export_id}/cancel")
def cancel_export(export_id: UUID, db: Session = Depends(get_db),
                  current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    return _job_response(queue.change_export_queue(db, str(export_id), current_user, retry=False),
                         current_user, timezone_context(db))


@router.post("/{export_id}/retry")
def retry_export(export_id: UUID, db: Session = Depends(get_db),
                 current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS))):
    return _job_response(queue.change_export_queue(db, str(export_id), current_user, retry=True),
                         current_user, timezone_context(db))


@router.delete("/{export_id}")
def delete_export(
    export_id: str,
    request: Request,
    confirm: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    if not confirm:
        raise HTTPException(status_code=422, detail="export_delete_confirmation_required")
    return delete_archive_export_job(db, export_id=export_id, actor=current_user, request=request)


@router.post("/{export_id}/generate")
def generate_export(
    export_id: str,
    request: Request,
    resume: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    job = generate_archive_export_job(db, export_id=export_id, actor=current_user, request=request, resume_interrupted=resume)
    return serialize_archive_export_job(job, ctx=timezone_context(db))


@router.post("/{export_id}/manifest")
def create_export_manifest(
    export_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    return create_archive_export_manifest(db, export_id=export_id, actor=current_user, request=request)


@router.get("/{export_id}/manifest")
def get_export_manifest(
    export_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    return read_archive_export_manifest(db, export_id=export_id)


@router.get("/{export_id}/download")
def download_export(
    export_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    verified, filename, media_type = prepare_archive_export_download(
        db,
        export_id=export_id,
        actor=current_user,
        request=request,
    )
    # This route shares its request-scoped session with the permission check.
    # The audit refresh starts a new transaction after the audit commit.
    try:
        db.rollback()  # release the read transaction; keep dependency ownership of the session
    except Exception:
        verified.close()
        raise
    return _VerifiedArchiveFileResponse(verified, media_type=media_type, filename=filename)


@router.post("/{export_id}/download-token")
def issue_export_download_token(
    export_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    job = get_export_job(db, export_id)
    if not job:
        raise HTTPException(status_code=404, detail="Export job not found")
    metadata = serialize_archive_export_job(job, ctx=timezone_context(db))
    if not metadata["download_ready"]:
        raise HTTPException(status_code=409, detail="manifest_not_ready")
    # The file is verified on /file, not while issuing
    # a small capability. Tokens are per artifact and recheck current user rights.
    token, expires_at = create_media_token(
        user=current_user, scope="archive-export-download",
        resource={"export_id": export_id, "checksum": job.internal_checksum, "action": "download"},
    )
    return {**media_token_response(token, expires_at), "export_id": export_id,
            "filename": metadata["filename"], "size_bytes": metadata["output_size_bytes"]}


@router.get("/{export_id}/file")
def download_export_file(
    export_id: str, request: Request,
    media_token: str | None = Query(default=None),
    db: Session = Depends(get_db, scope="function"),
):
    job = get_export_job(db, export_id)
    if not job:
        raise HTTPException(status_code=404, detail="Export job not found")
    actor = validate_media_token(
        db, token=media_token, scope="archive-export-download",
        resource={"export_id": export_id, "checksum": job.internal_checksum, "action": "download"},
        permission=PERMISSION_EXPORT_RECORDINGS, request=request, media_area="archive-export-download",
    )
    verified, filename, media_type = prepare_archive_export_download(
        db, export_id=export_id, actor=actor, request=request,
    )
    return _VerifiedArchiveFileResponse(verified, media_type=media_type, filename=filename,
                                        headers={"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
                                                 "ETag": f'"{verified.checksum}"'})


@router.get("/{export_id}/manifest/download")
def download_export_manifest(
    export_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_permission(PERMISSION_EXPORT_RECORDINGS)),
):
    payload, filename = prepare_archive_manifest_download(
        db,
        export_id=export_id,
        actor=current_user,
        request=request,
    )
    return Response(
        content=payload,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
