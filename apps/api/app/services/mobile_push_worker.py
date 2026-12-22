"""API-process worker: sleeps on PostgreSQL NOTIFY / local socket when idle.

No recurring health subprocesses, NAS polling by a sleeping phone, or idle DB
scans. A bounded retry timer exists only after an actual failed delivery.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import select
import socket
import threading
import uuid
import time
from datetime import datetime, timedelta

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


def wake_mobile_push_worker(_future=None):
    with _guard:
        channel = _write
    if channel:
        try:
            channel.send(b"1" if _future is None else b"2")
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
            # Do not inherit the old per-device 30-minute block after an upgrade.
            event_due = bool(wants_events and (event_retry and datetime.fromisoformat(event_retry) > now + timedelta(seconds=30)
                                              or due(event_retry)))
            badge_due = bool(badge_pending and due(badge_retry))
        except (TypeError, ValueError):
            continue  # An invalid private registration must not block the other phones.
        if event_due or badge_due:
            ready.append((identifier, event_due, badge_due))
    return ready, future


MAX_SENDERS = 4


def _send(identifier, owner, kind, queued_clock):
    deferred = []
    preview = threading.Event()
    started = time.monotonic()
    try:
        if kind == "badge":
            progressed = deliver_badge(SessionLocal, identifier, owner, defer=deferred.append)
            elapsed = time.monotonic() - started
            if elapsed >= .5:
                logging.getLogger("uvicorn.error.kmvms.push_delivery").info(
                    "push_background type=badge elapsed_ms=%d", round(elapsed * 1000))
        else:
            progressed = deliver_one(SessionLocal, identifier, owner, defer=deferred.append,
                queued_clock=queued_clock, preview_only=kind == "photo",
                schedule_preview=preview.set if kind == "event" else None)
        return progressed, deferred, preview.is_set()
    except Exception:
        _log.warning("mobile_device_retry")
        return False, [now_utc() + timedelta(seconds=30)], False


def _dispatch(pool, owner, pending, busy, photos=None, queued=None):
    # Keep one ordered alarm lane and one silent lane per device. A new
    # alarm can overtake a running badge/photo; not another alarm.
    if photos is None:
        photos = {}
    if queued is None:
        queued = {}

    def launch(identifier, kind, key):
        future = pool.submit(_send, identifier, owner, kind,
                             queued.pop((identifier, kind), time.monotonic()))
        busy[key] = future
        future.add_done_callback(wake_mobile_push_worker)

    for identifier, (event, badge) in list(pending.items()):
        if len(busy) >= MAX_SENDERS or _stop.is_set():
            return
        if not event or identifier in busy:
            continue
        if badge:
            pending[identifier] = (False, True)
        else:
            pending.pop(identifier)
        launch(identifier, "event", identifier)

    # Silent sends cannot occupy all workers. No extra tasks in the executor.
    for identifier in dict.fromkeys((*photos, *pending)):
        if len(busy) >= MAX_SENDERS or _stop.is_set():
            return
        if sum(isinstance(key, tuple) for key in busy) >= MAX_SENDERS // 2:
            return
        key = (identifier, "silent")
        if identifier in busy or key in busy:
            continue
        if identifier in photos:
            photos.pop(identifier)
            launch(identifier, "photo", key)
        elif pending[identifier][1]:
            pending.pop(identifier)
            launch(identifier, "badge", key)


def _run():
    import psycopg
    connection = None
    pending, busy, deadlines = {}, {}, {}
    photos, queued = {}, {}
    pool = ThreadPoolExecutor(max_workers=MAX_SENDERS, thread_name_prefix="push-send")
    refresh = True
    next_scan = None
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
                now = now_utc()
                for identifier, future in list(busy.items()):
                    if future.done():
                        progressed, waits, photo = future.result()
                        if photo:
                            photos[identifier] = True
                            queued.setdefault((identifier, "photo"), time.monotonic())
                        del busy[identifier]
                        if waits:
                            deadlines[identifier] = min(waits)
                        refresh |= bool(progressed)
                for identifier, due in list(deadlines.items()):
                    if due <= now:
                        del deadlines[identifier]
                        refresh = True
                if refresh or (next_scan and next_scan <= now):
                    with SessionLocal() as db:
                        work, later = _due_work(db, now)
                    next_scan = min(later, default=None)
                    refresh = False
                    for identifier, event_due, badge_due in work:
                        if event_due:
                            queued.setdefault((identifier, "event"), time.monotonic())
                        else:
                            queued.pop((identifier, "event"), None)
                        pending[identifier] = (event_due, badge_due)
                _dispatch(pool, owner, pending, busy, photos, queued)
                due = min([*deadlines.values(), *([next_scan] if next_scan else [])], default=None)
                timeout = max(.01, (due - now_utc()).total_seconds()) if due else None
                ready, _, _ = select.select([_read, connection], [], [], timeout)
                if _read in ready:
                    try:
                        while data := _read.recv(1024):
                            refresh |= b"1" in data
                    except BlockingIOError:
                        pass
                if connection in ready:
                    refresh = True
                    # The socket is already readable; this drains libpq's notification queue.
                    for _notice in connection.notifies(timeout=0.01, stop_after=256):
                        pass
            except Exception:
                # Never interpolate exception strings: endpoints are capability secrets.
                refresh = True
                _log.warning("mobile_push_worker_retry")
                connection.close()
                connection = None
                _ready.clear()
                _stop.wait(30)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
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
