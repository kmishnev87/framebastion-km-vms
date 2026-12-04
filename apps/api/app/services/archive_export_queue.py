"""One durable FIFO across compatible clip and package stores."""
import logging
import threading
import time

from fastapi import HTTPException
from sqlalchemy import text

from app.core.permissions import PERMISSION_EXPORT_RECORDINGS, user_has_permission
from app.db.session import SessionLocal
from app.models.recording import ArchiveExportJob
from app.models.user import User
from app.services import archive_exports as exports
from app.services.archive_export_packages import package_manifest_path, package_output_path, reset_package_items
from app.services.archive_export_storage import export_job_index, export_job_model, get_export_job
from app.services.archive_export_state import decoded_status, encoded_status, job_status, stored_statuses

log = logging.getLogger(__name__)
PENDING = (exports.EXPORT_STATUS_SCHEDULED, exports.EXPORT_STATUS_RENDERING, exports.EXPORT_STATUS_CANCELLING)
RETRYABLE = (exports.EXPORT_STATUS_INTERRUPTED, exports.EXPORT_STATUS_FAILED,
             exports.EXPORT_STATUS_CANCELLED, exports.EXPORT_STATUS_QUEUED)
_wake = threading.Event()
_stop = threading.Event()
_worker = None


class RenderControl:
    def __init__(self, job_id, session_factory=SessionLocal, stopping=_stop, *, model=ArchiveExportJob, stored_rendering=None):
        self.job_id, self.session_factory, self.stopping = job_id, session_factory, stopping
        self.model = model
        self.stored_rendering = stored_rendering or exports.EXPORT_STATUS_RENDERING
        self.next_check, self.persisted, self.target = 0.0, 0, 0

    def check(self, percent=None):
        if self.stopping.is_set():
            raise RuntimeError("export_interrupted")
        if percent is not None:
            self.target = max(percent, self.target)
        now = time.monotonic()
        if now < self.next_check:
            return
        self.next_check = now + 1
        with self.session_factory() as db:
            state = db.query(self.model.status).filter_by(id=self.job_id).scalar()
            if state != self.stored_rendering:
                raise RuntimeError("export_cancelled" if state in stored_statuses(exports.EXPORT_STATUS_CANCELLING) else "export_interrupted")
            if self.target > self.persisted:
                db.query(self.model).filter_by(id=self.job_id, status=self.stored_rendering).update(
                    {self.model.progress_percent: self.target}, synchronize_session=False)
                db.commit()
                self.persisted = self.target


def wake_export_worker():
    _wake.set()


def change_export_queue(db, job_id, actor, *, retry):
    if retry and db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:namespace, :actor)"), {"namespace": 814218, "actor": actor.id})
    job = get_export_job(db, job_id, actor_id=actor.id, lock=True)
    if job is None:
        raise HTTPException(404, "Export job not found")
    phase = decoded_status(job.status)
    if retry:
        if phase in PENDING or phase == exports.EXPORT_STATUS_DONE:
            return job
        if phase not in RETRYABLE:
            raise HTTPException(409, "Export job cannot be retried")
        if phase != exports.EXPORT_STATUS_QUEUED:
            exports.assert_active_job_limit(db, actor)
        job.status = job_status(job, exports.EXPORT_STATUS_SCHEDULED)
        if job.package_items is not None:
            job.package_items = reset_package_items(job.package_items)
        job.expires_at = exports._utcnow_naive() + exports.EXPORT_JOB_EXPIRES_AFTER
        job.progress_percent, job.error_code, job.sanitized_error_message = 0, None, None
    elif phase in (exports.EXPORT_STATUS_SCHEDULED, exports.EXPORT_STATUS_QUEUED):
        job.status = job_status(job, exports.EXPORT_STATUS_CANCELLED)
    elif phase == exports.EXPORT_STATUS_RENDERING:
        job.status = job_status(job, exports.EXPORT_STATUS_CANCELLING)
    elif phase in (exports.EXPORT_STATUS_CANCELLING, exports.EXPORT_STATUS_CANCELLED):
        return job
    else:
        raise HTTPException(409, "Export job is no longer active")
    job.updated_at = exports._utcnow_naive()
    db.commit()
    wake_export_worker()
    return job


def recover_interrupted(db):
    index = export_job_index("id", "status")
    for store, job_id in db.query(index.store, index.id).filter(
        index.status.in_(stored_statuses(exports.EXPORT_STATUS_RENDERING, exports.EXPORT_STATUS_CANCELLING))
    ).all():
        lock = exports._generation_lock(job_id)
        if not lock.acquire(blocking=False):
            continue
        try:
            with exports._generation_database_lease(db, job_id):
                job = db.query(export_job_model(store)).filter_by(id=job_id).populate_existing().with_for_update().one_or_none()
                phase = decoded_status(job.status) if job is not None else None
                if phase not in (exports.EXPORT_STATUS_RENDERING, exports.EXPORT_STATUS_CANCELLING):
                    db.rollback()
                    continue
                root = exports._export_root()
                exports._reclaim_interrupted_parts(root, exports._safe_child(root, exports.EXPORT_TEMP_DIR), job)
                if job.package_items is None:
                    output = exports._v2_output_path(root, job_id)
                    paths = (output, exports._render_receipt_path(job, output),
                             exports._safe_child(root, exports.EXPORT_MANIFEST_DIR, f"stage11_manifest_{job_id}.json"))
                else:
                    paths = (package_output_path(root, job_id), package_manifest_path(root, job_id))
                    job.package_items = reset_package_items(job.package_items)
                for path in paths:
                    if path is not None:
                        path.unlink(missing_ok=True)
                job.status = job_status(job, exports.EXPORT_STATUS_CANCELLED if phase == exports.EXPORT_STATUS_CANCELLING
                                        else exports.EXPORT_STATUS_INTERRUPTED)
                job.progress_percent, job.updated_at = 0, exports._utcnow_naive()
                db.commit()
        except HTTPException as error:
            db.rollback()
            if error.status_code != 409:
                raise
        finally:
            lock.release()


def _process_next(db, session_factory=SessionLocal, stopping=_stop):
    index = export_job_index("id", "actor_user_id", "status", "updated_at", "created_at")
    entry = db.query(index.store, index.id, index.actor_user_id, index.status).filter(
        index.status.in_(stored_statuses(exports.EXPORT_STATUS_SCHEDULED))).order_by(index.updated_at, index.created_at, index.id).first()
    if entry is None:
        return False
    store, job_id, actor_id, scheduled = entry
    portable = scheduled != exports.EXPORT_STATUS_SCHEDULED
    model = export_job_model(store)
    actor = db.get(User, actor_id) if actor_id else None
    if actor is None or not actor.is_active or not user_has_permission(actor.role, PERMISSION_EXPORT_RECORDINGS):
        code = "export_permission_revoked"
        db.query(model).filter_by(id=job_id, status=scheduled).update({
            model.status: encoded_status(exports.EXPORT_STATUS_FAILED, portable=portable), model.error_code: code,
            model.sanitized_error_message: exports._safe_public_message(code),
        }, synchronize_session=False)
        db.commit()
        return True
    try:
        exports.generate_archive_export_job(db, export_id=job_id, actor=actor,
                                            monitor=RenderControl(job_id, session_factory, stopping, model=model,
                                                stored_rendering=encoded_status(exports.EXPORT_STATUS_RENDERING, portable=portable)))
    except HTTPException as error:
        if error.status_code != 409:
            raise
        db.rollback()
        # A concurrent legacy request or cancellation won admission.
        if db.query(model.status).filter_by(id=job_id).scalar() == scheduled:
            db.rollback()
            stopping.wait(.5)
    return True


def _run():
    recover = True
    while not _stop.is_set():
        _wake.clear()
        try:
            with SessionLocal() as db:
                if recover:
                    recover_interrupted(db)
                    recover = False
                while not _stop.is_set() and _process_next(db):
                    pass
            _wake.wait()
        except Exception:
            # Transient storage/DB errors should not kill this process or
            # turn an interrupted render into a duplicate after restart.
            log.warning("Archive export worker will retry after an internal error", exc_info=True)
            recover = True
            _wake.wait(10)


def start_archive_export_worker():
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    _stop.clear()
    _worker = threading.Thread(target=_run, name="archive-export-queue", daemon=True)
    _worker.start()


def stop_archive_export_worker():
    _stop.set()
    _wake.set()
    if _worker is not None and _worker.is_alive():
        _worker.join(timeout=5)
