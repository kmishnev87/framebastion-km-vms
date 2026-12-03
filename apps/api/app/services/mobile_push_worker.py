"""API-process worker: sleeps on PostgreSQL NOTIFY / local socket when idle.

No recurring health subprocesses, NAS polling by a sleeping phone, or idle DB
scans. A bounded retry timer exists only after an actual failed delivery.
"""
from __future__ import annotations

import logging
import select
import socket
import threading
import uuid
from datetime import datetime

from sqlalchemy.engine import make_url
from sqlalchemy import or_

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.user import User
from app.models.workspace_layout import UserWorkspaceLayout
from app.services import mobile_push_store as store
from app.services.camera_events import attention_metadata, now_utc
from app.services.mobile_push import deliver_one
from app.services.mobile_badges import deliver_one as deliver_badge, is_current, registration_active

_log = logging.getLogger(__name__)
_guard = threading.Lock()
_thread = None
_stop = threading.Event()
_ready = threading.Event()
_read = _write = None


def wake_mobile_push_worker():
    with _guard:
        channel = _write
    if channel:
        try:
            channel.send(b"1")
        except (BlockingIOError, OSError):
            pass


def _due_work(db, now):
    """Project scheduling facts once, without loading endpoints or taking leases."""
    device = UserWorkspaceLayout
    layout = device.layout
    event_enabled, badge_enabled = layout["enabled"].as_boolean(), layout["badge_enabled"].as_boolean()
    rows = (store.query(db).outerjoin(User, User.id == device.user_id)
        .filter(device.layout_version == 1, or_(event_enabled.is_(True), badge_enabled.is_(True)))
        .with_entities(device.id, event_enabled, badge_enabled, layout["registered_at"].as_string(),
            layout["retry_at"].as_string(), layout["badge_retry_at"].as_string(), layout["badge_epoch"].as_string(),
            layout["badge_revision"], User.is_active, User.role)
        .order_by(device.id).all())
    version = attention_metadata(db) if any(row[2] for row in rows) else None
    ready, future = [], []

    def due(value):
        if value:
            until = datetime.fromisoformat(value)
            if until > now:
                future.append(until)
                return False
        return True

    for identifier, wants_events, wants_badge, registered, event_retry, badge_retry, epoch, revision, active, role in rows:
        try:
            badge_pending = wants_badge and (not registration_active(active, role, datetime.fromisoformat(registered), now)
                or not is_current(epoch, revision, version))
            event_due = bool(wants_events and due(event_retry))
            badge_due = bool(badge_pending and due(badge_retry))
        except (TypeError, ValueError):
            continue  # An invalid private registration must not block the other phones.
        if event_due or badge_due:
            ready.append((identifier, event_due, badge_due))
    return ready, future


def _run():
    import psycopg
    connection = None
    last_device = 0
    owner = "mobile-" + uuid.uuid4().hex
    try:
        while not _stop.is_set():
            if connection is None:
                try:
                    address = make_url(settings.database_url).set(drivername="postgresql").render_as_string(hide_password=False)
                    connection = psycopg.connect(address, autocommit=True, connect_timeout=5)
                    connection.execute("LISTEN kmvms_mobile_push")
                    _ready.set()
                except Exception:
                    _ready.clear()
                    if connection:
                        connection.close()
                    connection = None
                    _stop.wait(30)
                    continue
            try:
                with SessionLocal() as db:
                    ready, deferred = _due_work(db, now_utc())
                    pivot = next((i for i, work in enumerate(ready) if work[0] > last_device), 0)
                progressed = 0
                for identifier, event_due, badge_due in ready[pivot:] + ready[:pivot]:
                    last_device = identifier
                    if _stop.is_set():
                        return
                    worked = event_due and deliver_one(SessionLocal, identifier, owner, defer=deferred.append)
                    if badge_due:
                        worked = deliver_badge(SessionLocal, identifier, owner, defer=deferred.append) or worked
                    if worked:
                        progressed += 1
                    if progressed >= 32:
                        break
                if progressed:
                    continue  # Drain a real backlog in bounded, fair passes.
                due = min(deferred, default=None)
                timeout = max(.01, (due - now_utc()).total_seconds()) if due else None
                ready, _, _ = select.select([_read, connection], [], [], timeout)
                if _read in ready:
                    try:
                        while _read.recv(1024):
                            pass
                    except BlockingIOError:
                        pass
                if connection in ready:
                    # The socket is already readable; this drains libpq's notification queue.
                    for _notice in connection.notifies(timeout=0.01, stop_after=256):
                        pass
            except Exception:
                # Never interpolate exception strings: endpoints are capability secrets.
                _log.warning("mobile_push_worker_retry")
                connection.close()
                connection = None
                _ready.clear()
                _stop.wait(30)
    finally:
        _ready.clear()
        if connection:
            connection.close()


def start_mobile_push_worker():
    global _thread, _read, _write
    with _guard:
        if _thread and _thread.is_alive():
            return
        _stop.clear()
        _ready.clear()
        _read, _write = socket.socketpair()
        _read.setblocking(False)
        _write.setblocking(False)
        _thread = threading.Thread(target=_run, name="mobile-push", daemon=True)
        _thread.start()


def stop_mobile_push_worker():
    global _thread, _read, _write
    _stop.set()
    wake_mobile_push_worker()
    thread = _thread
    if thread:
        thread.join(timeout=15)
    with _guard:
        if _thread and _thread.is_alive():
            return
        for channel in (_read, _write):
            if channel:
                channel.close()
        _read = _write = _thread = None
