"""Versioned server-wide unread snapshots; silent, opt-in device delivery.

The existing JSON store and push worker own this state. No schema changes,
periodic polling, notification records or camera/recording operations.
"""
from __future__ import annotations

import json
from datetime import timedelta

from app.core.permissions import user_has_permission
from app.core.security import decrypt_text
from app.models.user import User
from app.models.storage_operation import StorageWorkerLease
from app.services import camera_events as events, mobile_push_store as store
from app.services.mobile_push_transport import PushDeliveryError, send_push
from app.services.storage_operations_foundation import acquire_worker_lease, check_worker_lease, release_worker_lease

def snapshot(db, _user_id):
    events.initialize_attention(db)
    state, count = events.shared_unread_snapshot(db)
    return events.versioned_unread_badge(state, count)


def touch(db):
    events.touch_attention(db)


def is_current(epoch, revision, state):
    return bool(state and epoch is not None and epoch == state.get("epoch")
                and type(revision) is int and type(state.get("revision")) is int and revision >= state["revision"])


def registration_active(active, role, registered_at, now):
    from app.services.mobile_push import REGISTRATION_DAYS
    return bool(active and user_has_permission(role, "view_live")
                and registered_at >= now - timedelta(days=REGISTRATION_DAYS))


def deliver_one(factory, device_id, owner, *, sender=send_push, defer=None):
    """Coalesce changed counts, with independent retries and registration fencing."""
    handle = None
    try:
        with factory() as db:
            row = store.get(db, device_id)
            now = events.now_utc()
            if row is None or not row.badge_enabled:
                return False
            user = db.get(User, row.user_id)
            if (user and registration_active(user.is_active, user.role, row.registered_at, now)
                    and is_current(row.badge_epoch, row.badge_revision, events.attention_metadata(db))):
                return False
            if row.badge_retry_at and row.badge_retry_at > now:
                if defer:
                    defer(row.badge_retry_at)
                return False
            handle = acquire_worker_lease(db, worker_key="mobile.badge." + str(device_id),
                owner_instance_id=owner, lease_seconds=45)
            if handle is None:
                lease = db.get(StorageWorkerLease, "mobile.badge." + str(device_id))
                if defer and lease:
                    defer(lease.lease_expires_at)
                return False
            # Acquisition commits. Recheck the latest device, policy and delay
            # in case another worker or login changed them during acquisition.
            check_worker_lease(db, handle, for_update=True)
            row = store.get(db, device_id, lock=True)
            now = events.now_utc()
            if row is None or not row.badge_enabled:
                return False
            if row.badge_retry_at and row.badge_retry_at > now:
                if defer:
                    defer(row.badge_retry_at)
                return False
            user = db.get(User, row.user_id)
            owner_id, fingerprint = row.user_id, row.configuration_hash
            if (not user or not registration_active(user.is_active, user.role, row.registered_at, now)
                    or not store.current(owner_id, fingerprint)):
                row.enabled, row.badge_enabled, row.subscription_encrypted = False, False, None
                row.save(); db.commit()
                return True
            value = snapshot(db, row.user_id)
            if not value or is_current(row.badge_epoch, row.badge_revision, value):
                return False
            revision = row.revision
            # Reading an already-read event does not wake a sleeping phone again.
            unchanged = row.badge_epoch == value["epoch"] and row.badge_count == value["count"]
            if not unchanged:
                try:
                    subscription = json.loads(decrypt_text(row.subscription_encrypted))
                except Exception:
                    subscription = None
            db.commit()
        failure = None
        if not unchanged:
            try:
                if not subscription:
                    raise PushDeliveryError("push_registration_invalid", permanent=True)
                if not store.current(owner_id, fingerprint):
                    return True
                sender(subscription, json.dumps(value, separators=(",", ":")))
            except PushDeliveryError as error:
                failure = error
            except Exception:
                failure = PushDeliveryError("push_delivery_unavailable")
        with factory() as db:
            # Hold the actual fencing row in the transaction that records the
            # result, not during HTTPS or in a separate committed transaction.
            check_worker_lease(db, handle, for_update=True)
            row = store.get(db, device_id, lock=True)
            if row is None or not row.badge_enabled or row.revision != revision:
                return True
            if failure:
                row.badge_failures = min(20, row.badge_failures + 1)
                if failure.permanent:
                    row.enabled, row.badge_enabled, row.subscription_encrypted = False, False, None
                    row.badge_retry_at = None
                else:
                    row.badge_retry_at = events.now_utc() + timedelta(seconds=min(1800, 30 * 2 ** min(row.badge_failures - 1, 6)))
            else:
                row.badge_epoch, row.badge_revision, row.badge_count = value["epoch"], value["revision"], value["count"]
                row.badge_retry_at, row.badge_failures = None, 0
            row.save(); db.commit()
        return True
    finally:
        if handle is not None:
            with factory() as db:
                release_worker_lease(db, handle)
