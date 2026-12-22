"""Durable mobile delivery state, separated from camera reception and UI markers."""
from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import DateTime, cast, func, or_, text, type_coerce

from app.core.permissions import user_has_permission
from app.core.security import decrypt_text, encrypt_text
from app.models.workspace_layout import UserWorkspaceLayout
from app.models.user import User
from app.models.storage_operation import StorageWorkerLease
from app.services import camera_events as events
from app.services.camera_event_frame_work import FIRST_PUSH_SECONDS
from app.services.mobile_push_transport import PushDeliveryError, send_push, validate_subscription
from app.services import mobile_push_store as store
from app.services import mobile_preview_store as previews
from app.services import mobile_delivery_queue as delivery
from app.services.storage_operations_foundation import acquire_worker_lease, release_worker_lease, check_worker_lease
from app.services.timezone_contract import timezone_context

MAX_USER_DEVICES = 16
REGISTRATION_DAYS = 90
DELIVERY_TTL_HOURS = 24
ZERO_ID = "00000000-0000-0000-0000-000000000000"
# This worker is hosted by Uvicorn; its configured stream retains INFO even
# where Python's root logger only shows warnings.
_delivery_log = logging.getLogger("uvicorn.error.kmvms.push_delivery")


def signal_change(db):
    """PostgreSQL notifications are delivered only if the event transaction commits."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_notify('kmvms_mobile_push', '')"))


def wake_local():
    from app.services.mobile_push_worker import wake_mobile_push_worker
    wake_mobile_push_worker()


def status(row, *, preview_updates=False):
    return {"device_id": row.device_id, "enabled": row.enabled, "badge_enabled": row.badge_enabled,
            "preview_updates": preview_updates, "revision": row.revision,
            "label": row.label, "status": row.last_status,
            "registered_at": row.registered_at.isoformat() + "Z",
            "last_sent_at": row.last_sent_at.isoformat() + "Z" if row.last_sent_at else None}


def register_device(db, user_id, device_id, revision, label, enabled, subscription, *, badge_enabled=False, preview_updates=False, missed_summary=False, session=None):
    normalized = validate_subscription(subscription) if enabled or badge_enabled else None
    configuration = {"label": label, "enabled": enabled, "subscription": normalized}
    if badge_enabled:
        configuration["badge_enabled"] = True
    preview_updates = enabled and preview_updates
    if preview_updates:
        configuration["preview_updates"] = True
    missed_summary = enabled and missed_summary
    if missed_summary:
        configuration["missed_summary"] = True
    # Preserve exact fingerprints of existing clients which never opted in.
    material = json.dumps(configuration, sort_keys=True, separators=(",", ":"))
    fingerprint = hashlib.sha256(material.encode()).hexdigest()
    # The account lock serializes creation/quota checks, not network delivery.
    db.query(User).filter(User.id == user_id).with_for_update().one()
    if session is not None:
        from app.core.user_sessions import validate_user_session_generation
        try:
            validate_user_session_generation({"uid": user_id, "usg": session[0], "asg": session[1]})
        except (ValueError, OSError):
            raise PermissionError from None
    bound = store.binding(user_id, create=True) + ":" + fingerprint
    row = store.by_user(db, user_id, device_id, lock=True)
    if row and (revision < row.revision or revision == row.revision and fingerprint != row.configuration_hash.split(":")[-1]):
        raise ValueError("mobile_push_revision_conflict")
    if row and revision == row.revision and row.configuration_hash == bound:
        return status(row, preview_updates=preview_updates)
    if row and not store.current(user_id, row.configuration_hash):
        row.enabled = False
    now = events.now_utc()
    if row is None:
        # Reinstalled phones do not fill the account forever with expired routes.
        for previous in store.query(db).filter(UserWorkspaceLayout.user_id == user_id).with_for_update().all():
            expired = store.decode(previous)
            if expired and expired.registered_at < now - timedelta(days=REGISTRATION_DAYS):
                previews.configure(db, expired, False)
                expired.enabled = False
                delivery.configure(db, expired)
                db.delete(previous)
        db.flush()
        if store.query(db).filter(UserWorkspaceLayout.user_id == user_id).count() >= MAX_USER_DEVICES:
            raise ValueError("mobile_push_device_limit")
        envelope = UserWorkspaceLayout(user_id=user_id, workspace_key=store.PREFIX + device_id, layout_version=1)
        db.add(envelope)
        row = store.Device(row=envelope,
            label=label, revision=revision, configuration_hash=fingerprint, enabled=False,
            subscription_encrypted=None, registered_at=now, cursor_at=now, cursor_id=ZERO_ID)
    if enabled and not row.enabled:
        latest = events.event_query(db).order_by(events.AuditEvent.created_at.desc(), events.AuditEvent.id.desc()).first()
        row.cursor_at = max(now, latest.created_at) if latest else now
        row.cursor_id = latest.id if latest and latest.created_at >= now else ZERO_ID
    new_activation = enabled and not row.enabled
    row.label, row.revision, row.configuration_hash = label, revision, bound
    row.subscription_encrypted = encrypt_text(json.dumps(normalized)) if normalized else None
    row.enabled, row.registered_at = enabled, now
    row.badge_enabled = badge_enabled
    row.badge_retry_at, row.badge_failures = None, 0
    if badge_enabled:
        row.badge_epoch, row.badge_revision, row.badge_count = None, -1, None
    row.retry_at, row.failures, row.last_status = None, 0, "registered" if enabled else "disabled"
    row.save()
    previews.configure(db, row, preview_updates, reset=new_activation)
    delivery.configure(db, row, missed_summary, reset=new_activation)
    if badge_enabled:
        from app.services.mobile_badges import snapshot
        snapshot(db, user_id)
    signal_change(db)
    db.commit()
    wake_local()
    return status(row, preview_updates=preview_updates)


def push_timestamp(value):
    """UTC-Z on the wire, including clients with older Android java.time."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def event_payload(event, *, update_preview=False):
    """No NAS address, password, access token, media URL, XML or arbitrary command."""
    data = {"v": 1, "type": "camera_event", "event_id": event["id"],
        "camera_id": event.get("camera_id"), "camera_name": (event.get("camera_name") or "")[:160],
        "kind": event["kind"], "objects": event.get("object_kinds") or [],
        "occurred_at": push_timestamp(event["occurred_at"])}
    ai = event.get("ai")
    if ai and ai.get("condition") in {"presence", "enter", "exit", "dwell", "crossing", "scene"}:
        data["ai_condition"] = ai["condition"]
    ready = event.get("snapshot_available") is True or bool(ai and ai.get("snapshot_available") is True)
    if event.get("camera_id") and (ready or update_preview or not ai and not event.get("clock_uncertain")):
        data["preview"] = True  # The phone retrieves only from its saved NAS.
        # A camera snapshot can still be in flight when this single push is sent.
        # Old clients keep working with the original optional preview flag.
        data["preview_ready"] = ready
        if update_preview and not ready:
            data["preview_update"] = True
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def send_test(db, user_id, device_id, *, sender=send_push):
    row = store.by_user(db, user_id, device_id, lock=True)
    if row is None or not row.enabled or not store.current(user_id, row.configuration_hash):
        raise ValueError("mobile_push_device_not_found")
    now = events.now_utc()
    if row.last_test_at and (now - row.last_test_at).total_seconds() < 30:
        raise ValueError("mobile_push_test_rate_limit")
    try:
        subscription = json.loads(decrypt_text(row.subscription_encrypted))
    except Exception:
        raise ValueError("mobile_push_subscription_invalid") from None
    row.last_test_at = now
    row.save()
    db.commit()
    identifier = str(uuid.uuid4())
    sender(subscription, json.dumps({"v": 1, "type": "delivery_test", "event_id": identifier,
        "occurred_at": push_timestamp(now)}))
    return {"status": "service_accepted", "test_id": identifier}


def _delivery_time(db):
    envelope = events.AuditEvent
    changed = envelope.event_metadata["mobile_notification_at"].as_string()
    # PostgreSQL timestamps and SQLite's canonical six-digit stored timestamps
    # need different casts, not a lossy seconds-only extraction.
    if db.get_bind().dialect.name == "sqlite":
        return type_coerce(func.coalesce(changed, envelope.created_at), DateTime)
    return func.coalesce(cast(changed, DateTime), envelope.created_at)


def _after(row, time_column):
    envelope = events.AuditEvent
    return or_(time_column > row.cursor_at,
        (time_column == row.cursor_at) & (envelope.id > row.cursor_id))


def _pick(db, device, now, defer):
    """Scan once, then consider independent retries. Caller holds the phone lock."""
    queue = delivery.Pending(db, device, delivery.get(db, device))
    cutoff = now - timedelta(hours=DELIVERY_TTL_HOURS)
    stamp = _delivery_time(db)
    batch = events.event_query(db).add_columns(stamp.label("delivery_at")).filter(
        events.AuditEvent.created_at >= cutoff, _after(device, stamp)
    ).order_by(stamp, events.AuditEvent.id).limit(delivery.BATCH).all()
    if not batch and not queue.items:
        return None, False
    ctx = timezone_context(db)
    preference = events.preferences(db, device.user_id)[0]
    changed = False
    summary = []

    def eligible(record, queued_at):
        nonlocal changed
        data = events.serialize(record, ctx=ctx)
        if queued_at < cutoff or not events.event_notification_allowed(db, device.user_id, preference, data, ctx):
            queue.items.pop(record.id, None)
            changed = True
            return None
        if delivery.overdue(data, now):
            if queue.summaries:
                summary.append((record.id, queued_at))
            else:
                queue.items.pop(record.id, None)
                changed = True  # Legacy clients retain history and their unread badge only.
            return None
        meta = record.event_metadata or {}
        missing = not data.get("snapshot_available")
        # Waiting for the publication lock must not buy another two seconds.
        started = record.created_at
        if meta.get("receipt_time"):
            try:
                started = min(started, datetime.fromisoformat(meta["receipt_time"]).astimezone(timezone.utc).replace(tzinfo=None))
            except (TypeError, ValueError, OverflowError):
                pass
        deadline = started + timedelta(seconds=FIRST_PUSH_SECONDS)
        if missing and meta.get("photo_fast") is True and now < deadline:
            queue.hold(record.id, deadline)
            if defer:
                defer(deadline)
            return None
        preview = bool(data.get("camera_id") and missing and meta.get("photo_pending", not data.get("ai"))
                       and previews.get(db, device) is not None)
        return ([record.id], queued_at, event_payload(data, update_preview=preview), preview, "event")

    retry_ids = queue.due(now, defer)
    chosen = None
    for record, queued_at in batch:
        device.cursor_at, device.cursor_id = queued_at, record.id
        if record.id in queue.items:
            continue
        chosen = eligible(record, queued_at)
        if chosen:
            break
    if not chosen and retry_ids:
        rows = events.event_query(db).add_columns(stamp.label("delivery_at")).filter(
            events.AuditEvent.created_at >= cutoff, events.AuditEvent.id.in_(retry_ids)).all()
        lookup = {record.id: (record, queued_at) for record, queued_at in rows}
        for key in retry_ids:
            if key not in lookup:
                queue.items.pop(key, None)  # deleted or expired
                changed = True
                continue
            chosen = eligible(*lookup[key])
            if chosen:
                break
    if not chosen and summary:
        group, summary = summary[:delivery.BATCH], summary[delivery.BATCH:]
        ids = [item[0] for item in group]
        payload = json.dumps({"v": 1, "type": "missed_events", "event_ids": ids}, separators=(",", ":"))
        chosen = (ids, group[0][1], payload, False, "missed_events")
    for identifier, queued_at in summary:
        queue.hold(identifier, queued_at)
    if chosen:
        # Durable before leaving the transaction, including process death
        # during HTTPS. A retry is deduplicated by event ID on the phone.
        for key in chosen[0]:
            queue.hold(key, now)
    if batch:
        device.save()
    if batch or changed or chosen:
        queue.save()
    return chosen, changed or len(batch) == delivery.BATCH


def deliver_one(factory, device_id, owner, *, sender=send_push, defer=None,
                preview_only=False, schedule_preview=None, queued_clock=None):
    """One fenced attempt, with no database transaction held during HTTPS I/O.

    A lost response may be resent. The phone deduplicates by NAS + event UUID;
    never claim exactly-once delivery over an unreliable network.
    """
    started_clock = time.monotonic()
    lease_key = ("mobile.preview." if preview_only else "mobile.push.") + str(device_id)
    handle = None
    try:
        with factory() as db:
            row = store.get(db, device_id)
            now = events.now_utc()
            if row is None or not row.enabled:
                return False
            if row.retry_at and now < row.retry_at <= now + timedelta(seconds=30):
                if defer:
                    defer(row.retry_at)
                return False
            handle = acquire_worker_lease(db, worker_key=lease_key, owner_instance_id=owner, lease_seconds=45)
            if handle is None:
                lease = db.get(StorageWorkerLease, lease_key)
                if defer and lease:
                    defer(lease.lease_expires_at)
                return False
            row = store.get(db, device_id, lock=True)
            now = events.now_utc()
            if row is None or not row.enabled:
                return False
            if row.retry_at and now < row.retry_at <= now + timedelta(seconds=30):
                if defer:
                    defer(row.retry_at)
                return False
            user = db.get(User, row.user_id)
            owner_id, fingerprint = row.user_id, row.configuration_hash
            if (not user or not user.is_active or not user_has_permission(user.role, "view_live")
                    or row.registered_at < now - timedelta(days=REGISTRATION_DAYS)
                    or not store.current(owner_id, fingerprint)):
                row.enabled, row.badge_enabled, row.subscription_encrypted, row.last_status = False, False, None, "registration_inactive"
                row.save()
                previews.configure(db, row, False)
                delivery.configure(db, row)
                db.commit()
                return True
            revision = row.revision
            selected, progressed = (None, False) if preview_only else _pick(db, row, now, defer)
            if selected:
                ids, cursor, payload, remember_preview, kind = selected
                identifier = ids[0]
                ready_id = None
            else:
                preview = previews.get(db, row)
                ready_id = previews.next_ready(db, preview, now, defer) if preview is not None else None
                if ready_id is None:
                    db.commit()
                    return progressed
                if schedule_preview is not None:
                    # Hand off only a wake-up. Re-read authorization, delivery state
                    # and the pending image under the photo lease before sending.
                    db.commit()
                    schedule_preview()
                    return progressed
                kind = "snapshot_ready"
                payload = json.dumps({"v": 1, "type": "snapshot_ready", "event_id": ready_id}, separators=(",", ":"))
            try:
                subscription = json.loads(decrypt_text(row.subscription_encrypted))
            except Exception:
                subscription = None
            db.commit()
        failure = None
        send_started = events.now_utc()
        send_clock = time.monotonic()
        try:
            if not subscription:
                raise PushDeliveryError("push_registration_invalid", permanent=True)
            if not store.current(owner_id, fingerprint):
                return True
            sender(subscription, payload)
        except PushDeliveryError as exc:
            failure = exc
        except Exception:
            failure = PushDeliveryError("push_delivery_unavailable")
        ended = events.now_utc()
        _delivery_log.info(
            "push_dispatch event=%s state=%s queued=%s sent=%s accepted=%s elapsed_ms=%d type=%s queue_ms=%s reason=%s count=%d worker_wait_ms=%d prepare_ms=%d",
            ready_id or identifier, "failed" if failure else "accepted",
            "-" if ready_id else push_timestamp(cursor), push_timestamp(send_started),
            "-" if failure else push_timestamp(ended), round((time.monotonic() - send_clock) * 1000), kind,
            "-" if ready_id else max(0, round((send_started - cursor).total_seconds() * 1000)),
            failure.diagnostic if failure else "-", 1 if ready_id else len(ids),
            round((started_clock - queued_clock) * 1000) if queued_clock is not None else 0,
            round((send_clock - started_clock) * 1000))
        with factory() as db:
            check_worker_lease(db, handle, for_update=True)
            row = store.get(db, device_id, lock=True)
            # A concurrent logout/endpoint rotation wins over this old result.
            if row is None or not row.enabled or row.revision != revision:
                return True
            if ready_id is not None:
                preview = previews.get(db, row)
                if preview is not None:
                    previews.finished(preview, ready_id, events.now_utc(), failure)
                    db.commit()
                return True
            queue = delivery.Pending(db, row, delivery.get(db, row))
            if failure:
                row.failures = min(20, row.failures + 1)
                row.last_status = failure.code
                if failure.permanent:
                    row.enabled, row.badge_enabled, row.subscription_encrypted, row.retry_at = False, False, None, None
                    previews.configure(db, row, False)
                    delivery.configure(db, row)
                else:
                    for key in ids:
                        queue.retry(key, ended)
                    queue.save()
                    # One failed item must not block a new event. Repeated
                    # transport failures rate-limit this phone, not the NAS.
                    if row.failures >= 2:
                        row.retry_at = ended + timedelta(seconds=min(30, 5 * 2 ** min(3, row.failures - 2)))
            else:
                for key in ids:
                    queue.items.pop(key, None)
                queue.save()
                row.retry_at, row.failures, row.last_status = None, 0, "service_accepted"
                row.last_sent_at = ended
                if remember_preview:
                    preview = previews.get(db, row)
                    if preview is not None:
                        previews.remember(preview, identifier, ended)
            row.save()
            db.commit()
        return True
    finally:
        if handle is not None:
            with factory() as db:
                release_worker_lease(db, handle)
