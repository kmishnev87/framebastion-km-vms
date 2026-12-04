"""One ZIP, one queued job, and at most one camera render on disk at a time."""
from __future__ import annotations

import errno
import hashlib
import os
import re
import subprocess
import tempfile
import uuid
from itertools import groupby
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from fastapi import HTTPException
from sqlalchemy import text

from app.models.camera import Camera
from app.models.recording import ArchiveExportJob, RecordingSegment
from app.services import archive_exports as exports
from app.services.archive_export_state import PORTABLE_FORMAT, PORTABLE_MODE, decoded_status, encoded_status, job_status
from app.services.archive_export_storage import get_export_job, lock_export_request_id, package_write_model
from app.services.portable_chronology import video_member, viewer_html

MAX_PACKAGE_CAMERAS = 16
PACKAGE_MANIFEST_TYPE = "archive_export_package"
_PACKAGE_METADATA_RESERVE = 1024 * 1024  # ZIP headers and the final passport still have to fit.
_COPY_BLOCK = 1024 * 1024
_INTERRUPT_CODES = {"export_cancelled", "export_interrupted"}


def _validate_camera_ids(camera_ids):
    if (not 2 <= len(camera_ids) <= MAX_PACKAGE_CAMERAS
            or any(type(value) is not int or value < 1 or value > 2**31 - 1 for value in camera_ids)
            or len(set(camera_ids)) != len(camera_ids)):
        raise exports._safe_error(422, "invalid_package_camera_ids")


def _display_items(items):
    # Planned segment IDs and operational I/O details are never client data.
    return [{key: value for key, value in item.items() if key != "source_ids"} for item in items]


def package_summary(job):
    items = _display_items(job.package_items)
    return {"items": items, "selected_count": len(items),
            **({"mode": PORTABLE_MODE} if job.format_hint == PORTABLE_FORMAT else {}),
            "ready_count": sum(item["status"] == "ready" for item in items),
            "without_recordings": sum(item["status"] == "no_recordings" for item in items),
            "failed_count": sum(item["status"] == "failed" for item in items)}


def _label(camera):
    label = exports._safe_text(exports.safe_camera_label(camera))
    return label if label and not exports._manifest_text_has_forbidden(label) else f"Camera {camera.id}"


def _plan_package(db, camera_ids, start, end):
    cameras = {camera.id: camera for camera in db.query(Camera).filter(Camera.id.in_(camera_ids))}
    if len(cameras) != len(camera_ids):
        raise exports._safe_error(404, "package_camera_not_found")
    items = {cid: {"camera_id": cid, "label": _label(cameras[cid]), "status": "no_recordings",
                   "recorded_seconds": 0, "estimated_bytes": None} for cid in camera_ids}
    rows = (exports._finalized_inventory(db).filter(RecordingSegment.camera_id.in_(camera_ids),
            exports._export_source_overlap(db, start, end))
            .order_by(RecordingSegment.camera_id, RecordingSegment.started_at, RecordingSegment.id)
            .limit(exports.MAX_SOURCE_SEGMENTS + 1).yield_per(exports.EXPORT_SOURCE_BATCH))

    def bounded_rows():
        for count, row in enumerate(rows, 1):
            if count > exports.MAX_SOURCE_SEGMENTS:
                raise exports._safe_error(413, "Too many source segments for export")
            yield row

    for camera_id, camera_rows in groupby(bounded_rows(), key=lambda row: row.camera_id):
        item = items[camera_id]
        try:
            plan = exports._plan_export_segments(db, camera_rows, start, end, check_files=False)
        except HTTPException as error:
            if error.status_code == 409:
                item.update(status="failed", error_code="source_missing")
            elif error.status_code != 404:
                raise
            continue
        item.update(status="queued", recorded_seconds=plan.recorded_seconds, estimated_bytes=plan.estimated_source_bytes or None,
                    source_ids=[segment.id for segment in plan.segments])
    return list(items.values())


def preview_export_package(db, camera_ids, start_ts, end_ts):
    _validate_camera_ids(camera_ids)
    start, end, _ = exports.validate_export_range(start_ts, end_ts, ctx=exports.timezone_context(db))
    items = _plan_package(db, camera_ids, start, end)
    eligible = [item for item in items if item["status"] == "queued"]
    try:
        budget = exports._export_write_budget(exports._export_root())
    except (OSError, RuntimeError):
        budget = 0
    estimate = sum((item["estimated_bytes"] or 0) for item in eligible) or None
    return {"items": _display_items(items), "exportable_count": len(eligible), "requested_seconds": (end - start).total_seconds(),
            "estimated_bytes": estimate, "free_bytes": budget, "can_start": bool(eligible and budget > _PACKAGE_METADATA_RESERVE),
            "estimate_exceeds_budget": estimate is not None and estimate + _PACKAGE_METADATA_RESERVE > budget}


def create_export_package(db, *, actor, camera_ids, start_ts, end_ts, request_id, title=None, reason=None, request=None):
    _validate_camera_ids(camera_ids)
    start, end, duration = exports.validate_export_range(start_ts, end_ts, ctx=exports.timezone_context(db))
    title = exports.clean_optional_text(title, max_length=exports.MAX_TITLE_LENGTH, field_name="title")
    reason = exports.clean_optional_text(reason, max_length=exports.MAX_NOTE_LENGTH, field_name="reason")
    job_id = str(request_id or uuid.uuid4())
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:namespace, :actor)"), {"namespace": 814218, "actor": actor.id})
    if request_id:
        lock_export_request_id(db, job_id)
    existing = get_export_job(db, job_id) if request_id else None
    if existing is not None:
        if (existing.actor_user_id != actor.id or existing.package_items is None
                or [item["camera_id"] for item in existing.package_items] != camera_ids or existing.start_ts != start
                or existing.end_ts != end or existing.title != title or existing.reason != reason):
            raise exports._safe_error(409, "Export request identifier already used")
        return existing
    exports.assert_active_job_limit(db, actor)
    items = _plan_package(db, camera_ids, start, end)
    if not any(item["status"] == "queued" for item in items):
        code = "package_sources_unavailable" if any(item["status"] == "failed" for item in items) else "package_no_recordings"
        raise exports._safe_error(409, code)
    try:
        if exports._export_write_budget(exports._export_root()) <= _PACKAGE_METADATA_RESERVE:
            raise RuntimeError("insufficient_export_space")
    except (OSError, RuntimeError):
        raise exports._safe_error(409, "insufficient_export_space") from None
    now = exports._utcnow_naive()
    job = package_write_model(db)(id=job_id, actor_user_id=actor.id, camera_id=None, camera_label_snapshot="package",
        start_ts=start, end_ts=end, duration_seconds=duration, title=title, reason=reason,
        status=encoded_status(exports.EXPORT_STATUS_SCHEDULED, portable=True), format_hint=PORTABLE_FORMAT,
        progress_percent=0, package_items=items,
        source_segment_count=sum(len(item.get("source_ids", ())) for item in items),
        estimated_source_bytes=sum(item["estimated_bytes"] or 0 for item in items),
        created_at=now, updated_at=now, expires_at=now + exports.EXPORT_JOB_EXPIRES_AFTER)
    db.add(job)
    db.commit()
    exports.create_event(db=db, actor=actor, category="archive", event_type="archive_export_job_created", severity="info",
        message_ru="Пакет клипов поставлен в очередь", message_en="Export package queued", target_type="archive_export_job",
        target_id=job_id, metadata={"export_job_id": job_id, "camera_count": len(items), "source_segment_count": job.source_segment_count},
        ip_address=exports.request_ip(request), user_agent=exports.request_user_agent(request))
    return job


def package_output_path(root, job_id):
    return exports._safe_child(root, exports.EXPORT_OUTPUT_DIR, f"stage11_package_{job_id}.zip")


def package_manifest_path(root, job_id):
    return exports._safe_child(root, exports.EXPORT_MANIFEST_DIR, f"stage11_package_manifest_{job_id}.json")


def reset_package_items(items):
    return [dict({key: value for key, value in item.items() if not key.startswith("output_")}, status="queued", error_code=None)
            if item.get("source_ids") else dict(item) for item in items]


class _CameraProgress:
    def __init__(self, monitor, index, count):
        self.monitor, self.index, self.count = monitor, index, count

    def check(self, percent=None):
        self.monitor.check(None if percent is None else int((self.index + percent / 100) * 90 / self.count))


def _pack_error(error):
    if isinstance(error, subprocess.TimeoutExpired):
        return "generation_timeout"
    if isinstance(error, OSError) and error.errno in {errno.ENOSPC, errno.EFBIG}:
        return "insufficient_export_space"
    code = str(error)
    if code == "portable_timeline_validation_failed":
        return "output_validation_failed"
    if code in _INTERRUPT_CODES | {"insufficient_export_space", "source_missing", "output_validation_failed"}:
        return code
    if code == "source_mutated":
        return "source_missing"
    if code == "incompatible_segments":
        return "invalid_source_recording"
    return "generation_failed"


def _camera_member(item, index):
    name = re.sub(r"[^\w-]", "_", item["label"]).strip("_")[:72] or "camera"
    return f"{index + 1:02d}-{name}-{item['camera_id']}.mkv"


def _append_camera(archive, member, path, size):
    info = ZipInfo(member)
    info.file_size = size
    info.compress_type = ZIP_STORED
    with path.open("rb") as source, archive.open(info, "w", force_zip64=True) as destination:
        copied = 0
        for data in iter(lambda: source.read(_COPY_BLOCK), b""):
            exports._render_checkpoint()
            destination.write(data)
            copied += len(data)
        if copied != size:
            raise RuntimeError("output_validation_failed")


def _archive_checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(_COPY_BLOCK), b""):
            exports._render_checkpoint()
            digest.update(block)
        os.fsync(source.fileno())
    return digest.hexdigest()


def generate_export_package(db, job, actor, root):
    """Runs after the existing queue has acquired both writer leases and claimed the job."""
    job_id = job.id
    output = package_output_path(root, job_id)
    manifest_path = package_manifest_path(root, job_id)
    # Finish an existing legacy job in its recorded format; never create a new
    # MKV-only package or reinterpret an old request identifier on upgrade.
    portable = job.format_hint == PORTABLE_FORMAT
    parent = exports._RENDER_CONTROL.get()
    items = reset_package_items(job.package_items)
    work_count = sum(bool(item.get("source_ids")) for item in items)
    selected_items, work_index, published = [], 0, False
    try:
        temporary_root = exports._safe_child(root, exports.EXPORT_TEMP_DIR)
        temporary_root.mkdir(parents=True, exist_ok=True)
        ctx = exports.timezone_context(db)
        start, end, reason = job.start_ts, job.end_ts, job.reason
        db.commit()
        with tempfile.TemporaryDirectory(prefix=f"stage11_stage2_{job_id}_", dir=temporary_root) as directory:
            stage = exports._safe_child(temporary_root, os.path.basename(directory))
            staged_zip = stage / "package.zip"
            with ZipFile(staged_zip, "w", compression=ZIP_STORED, allowZip64=True) as archive:
                for index, item in enumerate(items):
                    enriched = {}
                    exports._render_checkpoint()
                    if sources_ids := item.get("source_ids"):
                        item.update(status="running", error_code=None)
                        job.package_items = [dict(row) for row in items]
                        db.commit()
                        subjob = ArchiveExportJob(camera_id=item["camera_id"], start_ts=start, end_ts=end, source_segment_ids=sources_ids)
                        token = exports._RENDER_CONTROL.set(_CameraProgress(parent, work_index, work_count))
                        try:
                            with tempfile.TemporaryDirectory(prefix="camera-", dir=stage) as camera_directory:
                                try:
                                    sources = exports.revalidate_job_sources(db, subjob)
                                    db.commit()
                                    camera_stage = exports._safe_child(stage, os.path.basename(camera_directory))
                                    if portable:
                                        from app.services.portable_chronology.render import render_portable_camera
                                        path, size, duration, checksum, coverage = render_portable_camera(subjob, sources, camera_stage, root)
                                    else:
                                        plan = exports._render_plan(sources, subjob)
                                        path, size, duration, checksum, coverage = exports._render_camera_clip(
                                            subjob, sources, plan, camera_stage, root, ctx)
                                    if exports._export_write_budget(root) < size + _PACKAGE_METADATA_RESERVE:
                                        raise RuntimeError("insufficient_export_space")
                                except (HTTPException, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
                                    code = _pack_error(error)
                                    db.rollback()
                                    if code in _INTERRUPT_CODES:
                                        raise RuntimeError(code) from None
                                    item.update(status="failed", error_code=code)
                                else:
                                    # A failed write into ZIP invalidates the package; a failed individual render does not.
                                    member = (video_member(job_id, item["camera_id"], item["label"], checksum)
                                              if portable else _camera_member(item, index))
                                    _append_camera(archive, member, path, size)
                                    item.update(status="ready", output_size_bytes=size, output_duration_seconds=duration)
                                    enriched = {"file": member, "sha256": checksum, "coverage": coverage}
                        finally:
                            exports._RENDER_CONTROL.reset(token)
                        work_index += 1
                        exports._render_checkpoint(int(work_index * 90 / work_count))
                        job.package_items = [dict(row) for row in items]
                        db.commit()
                    selected_items.append({**_display_items([item])[0], **enriched})
                if not any(item["status"] == "ready" for item in items):
                    if any(item.get("error_code") == "insufficient_export_space" for item in items):
                        raise RuntimeError("insufficient_export_space")
                    raise RuntimeError("package_no_output")
                passport = {"schema_version": exports.MANIFEST_SCHEMA_VERSION, "manifest_type": PACKAGE_MANIFEST_TYPE,
                    "export_job": {"id": job_id}, "requested": {"start_utc": exports._iso(start), "end_utc": exports._iso(end),
                    "start_local": exports.storage_utc_to_system(start, ctx).isoformat(), "end_local": exports.storage_utc_to_system(end, ctx).isoformat()},
                    "cameras": selected_items}
                if reason and not exports._manifest_text_has_forbidden(reason):
                    passport["reason"] = reason
                if portable:
                    passport.update(viewer_version=1, package_id=job_id)
                    passport["requested"]["timezone"] = ctx.name
                payload = exports._manifest_json_bytes(passport)
                html = None
                if portable:
                    html = viewer_html({"viewer_version": 1, "package_id": job_id, "requested": passport["requested"],
                        "cameras": [{**{key: item[key] for key in ("camera_id", "label", "status", "file", "sha256",
                                      "output_size_bytes", "output_duration_seconds")},
                                     "coverage": {"episodes": item["coverage"]["episodes"]}}
                                    for item in selected_items if item["status"] == "ready"]})
                if exports._export_write_budget(root) < len(payload) + len(html or b"") + _PACKAGE_METADATA_RESERVE:
                    raise RuntimeError("insufficient_export_space")
                archive.writestr("passport.json", payload, compress_type=ZIP_STORED)
                if html is not None:
                    archive.writestr("Chronology.html", html, compress_type=ZIP_STORED)
                    archive.writestr("Read me.txt", ("Extract the whole ZIP and open Chronology.html.\n"
                        "Распакуйте весь ZIP и откройте Chronology.html.\n"
                        "请解压整个 ZIP 文件，然后打开 Chronology.html。\n").encode("utf-8-sig"), compress_type=ZIP_STORED)
            exports._render_checkpoint(94)
            checksum = _archive_checksum(staged_zip)
            passport["output"] = {"container": "zip", "size_bytes": staged_zip.stat().st_size, "sha256": checksum}
            payload = exports._manifest_json_bytes(passport)
            if exports._export_write_budget(root) < len(payload):
                raise RuntimeError("insufficient_export_space")
            staged_manifest = stage / "manifest.json"
            with staged_manifest.open("wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            exports._render_checkpoint(98)
            job = get_export_job(db, job_id, lock=True, required=True)
            if decoded_status(job.status) != exports.EXPORT_STATUS_RENDERING:
                raise RuntimeError("export_cancelled")
            output.parent.mkdir(parents=True, exist_ok=True)
            manifest_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged_zip, output)
            os.replace(staged_manifest, manifest_path)
            job.internal_output_path, job.internal_manifest_path = exports._relative_to_export_root(output), exports._relative_to_export_root(manifest_path)
            job.internal_checksum = checksum
            job.package_items = _display_items(items)
            job.status, job.progress_percent, job.updated_at = exports.EXPORT_STATUS_DONE, 100, exports._utcnow_naive()
            job.error_code, job.sanitized_error_message = None, None
            db.commit()
            published = True
        exports.create_event(db=db, actor=actor, category="archive", event_type="archive_export_generation_completed", severity="info",
            message_ru="Пакет клипов готов", message_en="Export package is ready", target_type="archive_export_job", target_id=job_id,
            metadata={"export_job_id": job_id, "output_container": "zip", "output_size_bytes": passport["output"]["size_bytes"],
                      "ready_count": sum(item["status"] == "ready" for item in items), "camera_count": len(items)})
        return job
    except (HTTPException, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        if published:
            raise
        db.rollback()
        job = get_export_job(db, job_id, lock=True, required=True)
        code = "export_cancelled" if decoded_status(job.status) == exports.EXPORT_STATUS_CANCELLING else str(error)
        if code in _INTERRUPT_CODES:
            job.package_items = reset_package_items(items)
            job.status = job_status(job, exports.EXPORT_STATUS_CANCELLED if code == "export_cancelled" else exports.EXPORT_STATUS_INTERRUPTED)
            job.progress_percent, job.updated_at = 0, exports._utcnow_naive()
            db.commit()
            return job
        if code != "package_no_output":
            code = _pack_error(error)
        # If packaging itself failed, no staged member is downloadable.
        job.package_items = [dict(item, status="failed", error_code=code) if item["status"] in {"ready", "running", "queued"} else item for item in items]
        return exports._mark_failed(db, job, code)
    finally:
        if not published:
            output.unlink(missing_ok=True)
            manifest_path.unlink(missing_ok=True)


def read_verified_package_manifest(job, verified):
    root = exports._export_root()
    path = exports._path_from_internal(job.internal_manifest_path)
    if verified.path != package_output_path(root, job.id) or not job.internal_checksum:
        raise exports._safe_error(409, "output_invalid")
    if path is None or path != package_manifest_path(root, job.id) or not path.is_file():
        raise exports._safe_error(409, "manifest_not_ready")
    manifest = exports._read_manifest_file(path)
    if (manifest.get("schema_version") != exports.MANIFEST_SCHEMA_VERSION or manifest.get("manifest_type") != PACKAGE_MANIFEST_TYPE
            or manifest.get("export_job") != {"id": job.id}
            or manifest.get("output") != {"container": "zip", "size_bytes": verified.info.st_size, "sha256": verified.checksum}):
        raise exports._safe_error(409, "manifest_invalid")
    return manifest
