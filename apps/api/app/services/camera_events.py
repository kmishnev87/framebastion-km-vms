"""Camera-event domain over the existing indexed event envelope.

Physical persistence is shared, not the administrative journal or its API.
Only normalized episodes are stored; no XML, camera credentials or heartbeats.
This additive domain needs no DDL and preserves the published schema-v10 path.
"""
from __future__ import annotations

import hashlib
import asyncio
import json
import threading
import uuid
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, case, func, or_, select, true
from sqlalchemy.orm import aliased

from app.models.audit_event import AuditEvent
from app.models.camera import Camera
from app.models.user import User
from app.models.workspace_layout import UserWorkspaceLayout
from app.services.onvif_events import EVENT_KINDS, KINDS, LEGACY_TOPIC_KINDS, SERVICE_HISTORY_TOPICS
from app.services import camera_alert_episodes as episodes
from app.services.camera_event_frame_work import notify_committed_frames, stage_deletions
from app.services.timezone_contract import format_storage_utc_iso, format_system_iso, timezone_context

CATEGORY = "camera_event"
READ_CATEGORY = "camera_event_read"
SHARED_ACK = "camera_event.acknowledged"
ATTENTION_STATE_ID = "10a6ac8a-5f1d-4b53-b81a-a396d5a3fef4"
PREFERENCE_KEY = "camera_events"
RETENTION_DAYS = 30
MAX_EVENTS = 100_000
CLEANUP_BATCH_SIZE = 2000
MAX_PAGE = 100
AI_ORIGIN = "nas_ai"
_listeners = {}
_listeners_guard = threading.Lock()
_unread_cache = OrderedDict()
_unread_guard = threading.Lock()
_unread_fill_guard = threading.Lock()
MAX_UNREAD_CACHE = 16


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


class _WatchPulse(asyncio.Event):
    history_changed = False

    def mark(self, migration_only):
        self.history_changed |= not migration_only
        self.set()


def _notify(user_id=None, *, migration_only=False):
    with _listeners_guard:
        listeners = [value for value in _listeners.values() if (user_id is None or value[0] == user_id)
                     and (not migration_only or value[3])]
    for _, loop, event, _ in listeners:
        try:
            loop.call_soon_threadsafe(event.mark, migration_only)
        except RuntimeError:
            pass


def notify_change(user_id=None):
    _notify(user_id)


def notify_migration_watchers():
    _notify(migration_only=True)


def listen(user_id, *, watch_migration=False):
    with _listeners_guard:
        if sum(value[0] == user_id for value in _listeners.values()) >= 8 or len(_listeners) >= 256:
            return None
        key, event = uuid.uuid4().hex, _WatchPulse()
        _listeners[key] = (user_id, asyncio.get_running_loop(), event, watch_migration)
        return key, event


def unlisten(key):
    with _listeners_guard:
        _listeners.pop(key, None)


def event_query(db):
    return db.query(AuditEvent).filter(AuditEvent.category == CATEGORY)


def preferences(db, user_id, *, lock=False):
    query = db.query(UserWorkspaceLayout).filter(UserWorkspaceLayout.user_id == user_id, UserWorkspaceLayout.workspace_key == PREFERENCE_KEY)
    row = (query.with_for_update() if lock else query).first()
    return preference_value(row.layout if row else {}), row


def preference_value(layout):
    value = dict(layout or {})
    return {"notifications": bool(value.get("notifications", True)), "camera_ids": value.get("camera_ids"),
            "kinds": None,  # Old clients still parse the field; it no longer filters delivery.
            "hours_enabled": bool(value.get("hours_enabled", False)),
            "start_minute": int(value.get("start_minute", 0)), "end_minute": int(value.get("end_minute", 0)),
            "schedule_mode": value.get("schedule_mode", "all"), "camera_schedules": value.get("camera_schedules") or {}}


def lock_notification_preferences(db, user_id):
    # Materialize the default row before locking: FOR UPDATE alone cannot lock
    # an absent row. No user-row lock that could invert ingestion's FK ordering.
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    db.execute(insert(UserWorkspaceLayout).values(user_id=user_id, workspace_key=PREFERENCE_KEY,
        layout_version=1, layout=preference_value({}), updated_at=now_utc()).on_conflict_do_nothing(
            index_elements=[UserWorkspaceLayout.user_id, UserWorkspaceLayout.workspace_key]))
    return preferences(db, user_id, lock=True)[0]


def save_preferences(db, user_id, value):
    value = {**value, "kinds": None}
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    statement = insert(UserWorkspaceLayout).values(user_id=user_id, workspace_key=PREFERENCE_KEY,
        layout_version=1, layout=value, updated_at=now_utc())
    db.execute(statement.on_conflict_do_update(index_elements=[UserWorkspaceLayout.user_id, UserWorkspaceLayout.workspace_key],
        set_={"layout": value, "updated_at": now_utc()}))
    db.commit()
    # Wake existing long polls so other signed-in clients can refresh personal
    # settings. Saving never acknowledges any event, including the old backlog.
    notify_change(user_id)
    return value


def read_expression(_user_id=None):
    marker = aliased(AuditEvent)
    return or_(AuditEvent.event_metadata["ai_notify"].as_boolean().is_(False),
               select(marker.id).where(marker.category == READ_CATEGORY, marker.event_type == SHARED_ACK,
                                       marker.target_id == AuditEvent.id).exists())


def unread_query(query, _user_id=None):
    # Each event has at most one canonical shared acknowledgement.
    marker = aliased(AuditEvent)
    return query.outerjoin(marker, and_(marker.category == READ_CATEGORY,
        marker.event_type == SHARED_ACK, marker.target_id == AuditEvent.id)).filter(
        marker.id.is_(None), AuditEvent.event_metadata["ai_notify"].as_boolean().is_not(False))


def _attention_version():
    return select(AuditEvent.event_metadata).where(AuditEvent.id == ATTENTION_STATE_ID).correlate(None).scalar_subquery()


def attention_metadata(db):
    return db.execute(select(_attention_version())).scalar_one()


def versioned_unread_badge(state, count):
    if not state or not state.get("epoch") or type(state.get("revision")) is not int or state["revision"] < 1:
        return None
    return {"v": 1, "type": "unread_badge", "epoch": state["epoch"], "revision": state["revision"], "count": count}


def _attention_key(db, state):
    return (db.get_bind(), state["generation"]) if state else None


def _stored_unread(state):
    if not state or state.get("unread_generation") != state.get("generation") or not state.get("generation"):
        return None
    value = state.get("unread_count")
    return value if type(value) is int and value >= 0 else None


def _stored_history_count(state):
    if not state or not state.get("generation") or state.get("history_generation") != state["generation"]:
        return None
    value = state.get("history_count")
    return value if type(value) is int and value >= 0 else None


def _history_count_sql(db):
    return event_query(db).with_entities(func.count()).correlate(None).scalar_subquery()


def _same_attention_generation(state):
    generation = (select(AuditEvent.event_metadata["generation"].as_string())
                  .where(AuditEvent.id == ATTENTION_STATE_ID).correlate(None).scalar_subquery())
    return generation == state["generation"]


def _remember_unread(db, state, count):
    key = _attention_key(db, state)
    if key is not None:
        with _unread_guard:
            _unread_cache[key] = count
            _unread_cache.move_to_end(key)
            while len(_unread_cache) > MAX_UNREAD_CACHE:
                _unread_cache.popitem(last=False)


def _known_unread(db):
    state = attention_metadata(db)
    stored = _stored_unread(state)
    if stored is not None:
        return state, stored
    with _unread_guard:
        return state, _unread_cache.get(_attention_key(db, state))


def _unread_scalar(db):
    return unread_query(event_query(db)).with_entities(func.count()).scalar_subquery()


def shared_unread_snapshot(db):
    state, count = _known_unread(db)
    if count is None:
        with _unread_fill_guard:
            state, count = _known_unread(db)
            if count is None:
                # Version and count use one database snapshot. A random cache
                # generation also prevents reuse after a rolled-back mutation.
                state, count = db.execute(select(_attention_version(), _unread_scalar(db))).one()
                _remember_unread(db, state, count)
    return state, count


def unread_count(db, _user_id=None, *, query=None, cached=False):
    if cached and query is None:
        return shared_unread_snapshot(db)[1]
    return unread_query(event_query(db) if query is None else query).count()


def marked_read_ids(db, _user_id, ids):
    return {row[0] for row in db.query(AuditEvent.target_id).filter(AuditEvent.category == READ_CATEGORY,
        AuditEvent.event_type == SHARED_ACK, AuditEvent.target_id.in_(ids)).all()} if ids else set()


def filtered(query, *, camera_id=None, kind=None, since=None, until=None, unread=False, user_id=None,
             source=None, rule=None, condition=None, rule_ref=None):
    if camera_id is not None:
        query = query.filter(AuditEvent.target_type == "camera", AuditEvent.target_id == str(camera_id))
    if kind:
        query = query.filter(or_(AuditEvent.event_type == "camera." + kind,
                                 AuditEvent.event_metadata["object_kind"].as_string() == kind,
                                 *(AuditEvent.event_metadata["object_kinds"][index].as_string() == kind for index in range(3)),
                                 AuditEvent.event_metadata["rule_kind"].as_string() == kind,
                                 (AuditEvent.event_type == "camera.other") & AuditEvent.event_metadata["topic"].as_string().in_(
                                     [topic for topic, label in LEGACY_TOPIC_KINDS.items() if label == kind])))
    origin = AuditEvent.event_metadata["origin"].as_string()
    if source == "ai" or rule or condition or rule_ref:
        query = query.filter(origin == AI_ORIGIN)
    elif source == "camera":
        query = query.filter(or_(origin.is_(None), origin != AI_ORIGIN))
    if rule and (term := rule.strip()):
        query = query.filter(AuditEvent.event_metadata["ai_rule_name"].as_string().icontains(term, autoescape=True))
    if rule_ref:
        rule_camera, rule_id = rule_ref.split(":", 1)
        query = query.filter(AuditEvent.target_type == "camera", AuditEvent.target_id == rule_camera,
                             AuditEvent.event_metadata["ai_rule_id"].as_string() == rule_id)
    if condition:
        query = query.filter(AuditEvent.event_metadata["ai_condition"].as_string() == condition)
    # Device events retain their receipt-time semantics; NAS AI knows when it captured the frame.
    capture = AuditEvent.event_metadata["ai_captured_epoch"].as_float()
    use_receipt = or_(origin.is_(None), origin != AI_ORIGIN, capture.is_(None))
    if since:
        query = query.filter(AuditEvent.created_at >= since - timedelta(seconds=5),
            or_(and_(use_receipt, AuditEvent.created_at >= since),
                and_(origin == AI_ORIGIN, capture >= since.replace(tzinfo=timezone.utc).timestamp())))
    if until:
        query = query.filter(AuditEvent.created_at <= until + timedelta(minutes=10),
            or_(and_(use_receipt, AuditEvent.created_at <= until),
                and_(origin == AI_ORIGIN, capture <= until.replace(tzinfo=timezone.utc).timestamp())))
    if unread:
        query = query.filter(~read_expression(user_id))
    return query


def ai_rule_options(db, *, camera_id=None, since=None):
    # Scope choices to retained history (including old rule names) without
    # consulting camera configuration or loading a page of event objects.
    rule_id = AuditEvent.event_metadata["ai_rule_id"].as_string()
    ranked = filtered(event_query(db), camera_id=camera_id, since=since, source="ai").filter(
        AuditEvent.target_type == "camera", AuditEvent.target_id.is_not(None),
        rule_id.is_not(None), rule_id != "",
    ).with_entities(
        AuditEvent.target_id.label("camera_id"), AuditEvent.target_name.label("camera_name"),
        rule_id.label("rule_id"), AuditEvent.event_metadata["ai_rule_name"].as_string().label("rule_name"),
        func.row_number().over(partition_by=(AuditEvent.target_id, rule_id),
            order_by=(AuditEvent.created_at.desc(), AuditEvent.id.desc())).label("position"),
    ).subquery()
    matches = db.query(ranked.c.camera_id, ranked.c.camera_name, ranked.c.rule_id, ranked.c.rule_name).filter(
        ranked.c.position == 1).order_by(ranked.c.camera_name, ranked.c.rule_name, ranked.c.camera_id, ranked.c.rule_id).all()
    return [{"ref": f"{row.camera_id}:{row.rule_id}", "camera_name": row.camera_name, "name": row.rule_name or ""}
            for row in matches]


def serialize(row, read=False, ctx=None):
    data = row.event_metadata or {}
    expires = episodes.timestamp(data.get("alert_episode_until"))
    active = data.get("active") if expires is None else episodes.epoch(now_utc()) < expires
    ended_at = data.get("ended_at") if expires is None else episodes.iso(expires) if not active else None
    kind = row.event_type.removeprefix("camera.")
    if kind == "other":
        kind = LEGACY_TOPIC_KINDS.get(data.get("topic"), kind)
    ai = data.get("origin") == AI_ORIGIN
    result = {"id": row.id, "camera_id": int(row.target_id) if row.target_type == "camera" and str(row.target_id).isdigit() else None,
            "camera_name": row.target_name, "kind": kind if kind in KINDS else "other",
            "occurred_at": data.get("occurred_at") or format_storage_utc_iso(row.created_at),
            "received_at": data.get("receipt_time") or row.created_at.replace(tzinfo=timezone.utc).isoformat(),
            "ended_at": ended_at, "active": active, "clock_uncertain": bool(data.get("clock_uncertain")),
            # This is an observation, not a promise that an old alarm is live now.
            "state_observed_at": data.get("last_seen_at") or format_storage_utc_iso(row.created_at),
            "initial_state": bool(data.get("initial_state")),
             "source_ambiguous": bool(data.get("source_ambiguous")), "occurrences": int(data.get("occurrences", 1)),
             "snapshot_available": data.get("ai_snapshot" if ai else "camera_snapshot") is True,
            "read": bool(read or (ai and data.get("ai_notify") is False)), "state_unconfirmed": bool(data.get("state_unconfirmed")),
            "topic": str(data.get("topic") or "")[:512],
            "object_kind": data.get("object_kind") if data.get("object_kind") in {"person", "vehicle", "animal"} else None,
            "object_kinds": [kind for kind in ("person", "vehicle", "animal") if kind in (data.get("object_kinds") or [data.get("object_kind")])],
            "rule_kind": data.get("rule_kind") if data.get("rule_kind") in EVENT_KINDS else None}
    if ai:
        condition = data.get("ai_condition")
        scope = data.get("ai_scope")
        if scope not in {"frame", "zone", "line"}:
            scope = "line" if condition == "crossing" else "zone" if condition in {"enter", "exit", "dwell"} else "frame"
        result["ai"] = {"condition": condition, "rule_id": data.get("ai_rule_id"), "scope": scope,
                        "rule_name": str(data.get("ai_rule_name") or "")[:48],
                        "snapshot_available": data.get("ai_snapshot") is True,
                        "false_positive": data.get("ai_false_positive") is True,
                        "notify_requested": data.get("ai_notify") is True}
    return result


def list_camera_events(db, user_id, *, limit=50, offset=0, selection_id=None, **filters):
    # One SQL statement gives the page, counts and cursor the same visibility,
    # even when a previously started writer commits with an earlier timestamp.
    snapshot = event_query(db)
    query = filtered(snapshot, user_id=user_id, **filters)
    latest = snapshot.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(1)
    state, cached_count = _known_unread(db)
    count_expression = _unread_scalar(db)
    if cached_count is not None:
        count_expression = case((_same_attention_generation(state), cached_count), else_=count_expression)
    history_expression = _history_count_sql(db)
    history_count = _stored_history_count(state)
    if history_count is not None:
        history_expression = case((_same_attention_generation(state), history_count), else_=history_expression)
    # With no active filter the same query supplies the history and the result
    # total. Read it once, in the same snapshot as the page.
    total_column = (query.with_entities(func.count()).scalar_subquery().label("total"),) if query is not snapshot else ()
    metadata = select(
        history_expression.label("history_count"),
        *total_column,
        count_expression.label("unread_count"), _attention_version().label("attention_state"),
        latest.with_entities(AuditEvent.created_at).scalar_subquery().label("created_at"),
        latest.with_entities(AuditEvent.id).scalar_subquery().label("id"),
    ).subquery()
    page = (query.add_columns(read_expression(user_id).label("is_read"))
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .offset(offset).limit(min(MAX_PAGE, limit)).subquery())
    rows = (db.query(aliased(AuditEvent, page), page.c.is_read, metadata)
            .select_from(metadata).outerjoin(page, true())
            .order_by(page.c.created_at.desc(), page.c.id.desc()).all())
    counts = rows[0]
    _remember_unread(db, counts.attention_state, counts.unread_count)
    ids = [row.id for row, *_ in rows if row is not None]
    selection = None
    if selection_id is not None:
        from app.services import camera_event_selections
        selected_row, members = camera_event_selections.load(db, user_id, selection_id)
        selection = camera_event_selections.describe(selected_row, members, ids)
    return {"items": [serialize(row, is_read) for row, is_read, *_ in rows if row is not None],
            "total": counts.total if total_column else counts.history_count, "limit": limit,
            "offset": offset, "unread_count": counts.unread_count,
            "unread_badge": versioned_unread_badge(counts.attention_state, counts.unread_count),
            "retention_days": RETENTION_DAYS, "max_events": MAX_EVENTS, "timezone": timezone_context(db).name,
            "read_cursor": cursor_for(counts) if counts.id is not None else None,
            "history_count": counts.history_count, "selection": selection}


def workspace_feed_page(db, user_id, *, through, older, camera_ids, limit, **filters):
    """Read-only scrolling history. No global counts or unread writes per page."""
    query = filtered(event_query(db), user_id=user_id, **filters).filter(AuditEvent.created_at <= through)
    if camera_ids is not None:
        query = query.filter(AuditEvent.target_type == "camera", AuditEvent.target_id.in_([str(v) for v in camera_ids]))
    if older:
        stamp, event_id = older
        query = query.filter(or_(AuditEvent.created_at < stamp,
            and_(AuditEvent.created_at == stamp, AuditEvent.id < event_id)))
    rows = query.order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).limit(limit + 1).all()
    page = rows[:limit]
    read_ids = marked_read_ids(db, user_id, [row.id for row in page])
    return {"items": [serialize(row, row.id in read_ids) for row in page],
            "next": cursor_for(page[-1]) if len(rows) > limit else None,
            "through": through.isoformat(timespec="microseconds") + "Z",
            "timezone": timezone_context(db).name}


def _insert_attention_rows(db, values):
    if not values:
        return 0
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    statement = insert(AuditEvent).values(values).on_conflict_do_nothing(index_elements=[AuditEvent.id])
    return len(db.execute(statement.returning(AuditEvent.id)).scalars().all())


def _attention_row(identifier, kind, *, target=None, actor=None, metadata=None, created=None):
    return {"id": identifier, "created_at": created or now_utc(), "actor_user_id": actor,
            "category": READ_CATEGORY, "event_type": kind, "severity": "info", "message_ru": "", "message_en": "",
            "target_type": "camera_event" if target else None, "target_id": target, "event_metadata": metadata or {}}


def _shared_ack(target, user_id, *, created=None):
    return _attention_row(str(uuid.uuid5(uuid.NAMESPACE_URL, f"km-vms-camera-shared-ack:{target}")),
                          SHARED_ACK, target=target, actor=user_id, created=created)


def initialize_attention(db, *, reconcile=False):
    """Adopt explicit acknowledgements without turning delivery mutes into reads.

    Claim creation and migration in one transaction so other API processes see
    either no common state yet or the entire backfill, never half the history.
    The old app's marks remain intact for rollback; no table or schema change.
    """
    exists = attention_metadata(db) is not None
    if exists and not reconcile:
        return False
    created = not exists and _insert_attention_rows(db, [_attention_row(ATTENTION_STATE_ID, "camera_event.attention_state",
        metadata={"epoch": str(uuid.uuid4()), "revision": 1, "generation": str(uuid.uuid4())})])
    if not created and not reconcile:
        return False
    legacy = aliased(AuditEvent)
    handled = aliased(AuditEvent)
    already_shared = select(handled.id).where(handled.category == READ_CATEGORY, handled.event_type == SHARED_ACK,
                                              handled.target_id == legacy.target_id).exists()
    ranked = (select(legacy.target_id, legacy.actor_user_id, legacy.created_at,
                     func.row_number().over(partition_by=legacy.target_id, order_by=(legacy.created_at, legacy.id)).label("rank"))
              .select_from(legacy).join(User, User.id == legacy.actor_user_id)
              .join(AuditEvent, and_(AuditEvent.id == legacy.target_id, AuditEvent.category == CATEGORY))
              .where(legacy.category == READ_CATEGORY, legacy.event_type == "camera_event.read",
                     legacy.event_metadata["automatic"].as_boolean().is_not(True),
                     User.role.in_(("owner", "admin", "operator")), ~already_shared).subquery())
    former = db.execute(select(ranked.c.target_id, ranked.c.actor_user_id, ranked.c.created_at)
                        .where(ranked.c.rank == 1).execution_options(yield_per=500))
    for batch in former.partitions(500):
        _insert_attention_rows(db, [_shared_ack(target, actor, created=stamp) for target, actor, stamp in batch])
    if created:
        state = _lock_attention(db)
        metadata = state.event_metadata
        count = db.execute(select(_unread_scalar(db))).scalar_one()
        total = db.execute(select(_history_count_sql(db))).scalar_one()
        state.event_metadata = {**metadata, "unread_count": count, "unread_generation": metadata["generation"],
                                "history_count": total, "history_generation": metadata["generation"]}
        db.flush()
    elif reconcile:
        # A previous binary may have been restored and written to this DB.
        # Reconcile missing marks before advancing the epoch's revision on
        # startup; the new process has no stale cache and devices recheck.
        touch_attention(db)
    return bool(created)


def reset_restored_badge_epoch(db):
    """Only invoked after importing a DB, never for a normal API restart."""
    state = db.query(AuditEvent).filter_by(id=ATTENTION_STATE_ID).with_for_update().first()
    if state is not None:
        state.event_metadata = {**(state.event_metadata or {}), "epoch": str(uuid.uuid4()),
                                "revision": 1, "generation": str(uuid.uuid4())}


def _lock_attention(db):
    return db.query(AuditEvent).filter_by(id=ATTENTION_STATE_ID).populate_existing().with_for_update().one()


def touch_attention(db, *, unread_delta=None, history_delta=None, publishing=None, clock_at=None):
    """Commit count and version with the history change, never after it."""
    from app.services.mobile_push import signal_change
    db.flush()
    baseline_includes_change = initialize_attention(db)
    state = _lock_attention(db)
    meta = state.event_metadata
    if publishing is not None:
        # This row lock lasts through commit. Both web and push cursors use
        # the indexed created_at, never the detector's out-of-order clock.
        last = meta.get("published_through")
        previous = (datetime.fromisoformat(last) if last else
                    event_query(db).with_entities(AuditEvent.created_at)
                    .filter(AuditEvent.id != publishing.id).order_by(AuditEvent.created_at.desc()).limit(1).scalar())
        received = publishing.created_at
        stamp = max(clock_at or now_utc(), received)
        if previous is not None and stamp <= previous:
            stamp = previous + timedelta(microseconds=1)
        publishing.event_metadata = {**publishing.event_metadata,
                                     "receipt_time": received.replace(tzinfo=timezone.utc).isoformat()}
        publishing.created_at = stamp
        meta = {**meta, "published_through": stamp.isoformat(timespec="microseconds")}
    count = _stored_unread(meta)
    if count is not None and unread_delta is not None and not baseline_includes_change:
        count += unread_delta
    elif not baseline_includes_change:
        count = None
    if count is None or count < 0:
        # Recovery, epoch repair or a writer from a rolled-back application
        # invalidates the stored generation; recompute under the same lock.
        count = db.execute(select(_unread_scalar(db))).scalar_one()
    total = _stored_history_count(meta)
    if not baseline_includes_change:
        total = total + history_delta if total is not None and history_delta is not None else None
    if total is None or total < 0:
        total = db.execute(select(_history_count_sql(db))).scalar_one()
    generation = str(uuid.uuid4())
    if history_delta:
        meta = {**meta, "markers_version": generation}
    state.event_metadata = {**meta, "revision": meta["revision"] + 1, "generation": generation,
                            "unread_count": count, "unread_generation": generation,
                            "history_count": total, "history_generation": generation}
    db.flush()
    signal_change(db)


def touch_event_photo(db):
    """Make an in-place photo update visible even between two watch requests."""
    from app.services.mobile_push import signal_change

    db.flush()
    initialize_attention(db)
    state = _lock_attention(db)
    meta = state.event_metadata
    change = str(uuid.uuid4())
    state.event_metadata = {
        **meta, "generation": change,
        **({"unread_generation": change} if _stored_unread(meta) is not None else {}),
        **({"history_generation": change} if _stored_history_count(meta) is not None else {}),
    }
    db.flush()
    signal_change(db)  # No unread revision or count change.


def _insert_read_markers(db, user_id, rows, *, automatic=False):
    if automatic:
        # These legacy-compatible rows only freeze per-user delivery decisions.
        return _insert_attention_rows(db, [_attention_row(
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"km-vms-camera-read:{user_id}:{row.id}")),
            "camera_event.read", target=row.id, actor=user_id, metadata={"automatic": True}) for row in rows])
    return _insert_attention_rows(db, [_shared_ack(row.id, user_id) for row in rows])


def unread_locked_events(db, rows):
    """Resolve acknowledgements after row locks were acquired, not before."""
    if not rows:
        return []
    query = event_query(db).filter(AuditEvent.id.in_([row.id for row in rows]))
    unread = {item[0] for item in unread_query(query).with_entities(AuditEvent.id)}
    return [row for row in rows if row.id in unread]


def auto_read_new_event(db, row, received):
    """Freeze personal push suppression when a NEW event is accepted.

    Users without saved preferences use the all-day/all-camera default.
    Suppression rows never acknowledge the shared event.
    Lock existing preference rows against a simultaneous settings save; neither
    a later client visit nor re-enabling alerts can rewrite this decision.
    """
    settings = db.query(UserWorkspaceLayout).filter(UserWorkspaceLayout.workspace_key == PREFERENCE_KEY).order_by(
        UserWorkspaceLayout.user_id).with_for_update().all()
    event, context = serialize(row), timezone_context(db)
    for setting in settings:
        if not notifications_allowed(preference_value(setting.layout), event, context, at=received):
            _insert_read_markers(db, setting.user_id, [row], automatic=True)


def automatic_read_ids(db, user_id, ids):
    return {row[0] for row in db.query(AuditEvent.target_id).filter(AuditEvent.category == READ_CATEGORY,
        AuditEvent.actor_user_id == user_id, AuditEvent.target_id.in_(ids),
        AuditEvent.event_metadata["automatic"].as_boolean().is_(True)).all()} if ids else set()


def event_notification_allowed(db, user_id, preference, event, ctx):
    # A muted event stays silent even if a phone was offline until alerts were
    # enabled again. Ordinary manual read markers keep their existing semantics.
    return notifications_allowed(preference, event, ctx) and not automatic_read_ids(db, user_id, [event["id"]])


def mark_read(db, user_id, ids):
    ids = list(dict.fromkeys(ids))[:200]
    rows = event_query(db).filter(AuditEvent.id.in_(ids)).order_by(AuditEvent.created_at, AuditEvent.id).with_for_update().all()
    changed = _insert_read_markers(db, user_id, unread_locked_events(db, rows))
    if changed:
        touch_attention(db, unread_delta=-changed, history_delta=0)
    db.commit()
    if changed:
        notify_change()
    return len(rows)


def through_snapshot(stamp, identifier):
    return or_(AuditEvent.created_at < stamp, (AuditEvent.created_at == stamp) & (AuditEvent.id <= identifier))


def mark_all_read(db, user_id, stamp, identifier):
    query = event_query(db).filter(~read_expression(user_id), through_snapshot(stamp, identifier)).order_by(AuditEvent.created_at, AuditEvent.id).with_for_update()
    marked = 0
    # Bounded database batches inside one atomic user action, not a request per
    # page or event. Deterministic markers make concurrent retries idempotent.
    scanned = 0
    while scanned < MAX_EVENTS:
        rows = query.limit(min(1000, MAX_EVENTS - scanned)).all()
        if not rows:
            break
        marked += _insert_read_markers(db, user_id, rows)
        scanned += len(rows)
    if marked:
        touch_attention(db, unread_delta=-marked, history_delta=0)
    db.commit()
    if marked:
        notify_change()
    return marked


def delete_camera_events(db, *, ids=None, through=None, actor=None):
    """Delete only explicitly selected episodes or a frozen history snapshot.

    Both the shared acknowledgement and private delivery suppressions are
    removed with the event. Archive video and the administrative log are separate.
    """
    if (ids is None) == (through is None):
        raise ValueError("camera_event_delete_scope_required")
    query = event_query(db)
    if ids is not None:
        identifiers = list(dict.fromkeys(ids))
        if not 1 <= len(identifiers) <= 200:
            raise ValueError("camera_event_delete_selection_invalid")
        query = query.filter(AuditEvent.id.in_(identifiers))
    else:
        query = query.filter(through_snapshot(*through))
    deleted = unread_deleted = 0
    frame_jobs = False
    try:
        # The retention cap is a cleanup policy, not permission to leave part
        # of an explicitly deleted snapshot behind when cleanup is catching up.
        while True:
            rows = query.order_by(AuditEvent.created_at, AuditEvent.id).limit(1000).with_for_update().all()
            if not rows:
                break
            batch = [row.id for row in rows]
            unread_deleted += len(unread_locked_events(db, rows))
            frame_jobs = stage_deletions(db, rows, now_utc()) or frame_jobs
            db.query(AuditEvent).filter(AuditEvent.category == READ_CATEGORY, AuditEvent.target_id.in_(batch)).delete(synchronize_session=False)
            deleted += event_query(db).filter(AuditEvent.id.in_(batch)).delete(synchronize_session=False)
        if deleted and actor is not None:
            from app.services.audit_log import create_event
            log = create_event(db=db, actor=actor, category="cameras", event_type="cameras.events.deleted",
                message_ru="Удалена история событий камер", message_en="Camera event history deleted",
                metadata={"count": deleted, "scope": "selected" if ids is not None else "history"}, commit=False)
            if log is None:
                raise RuntimeError("camera_event_delete_audit_failed")
        if deleted:
            touch_attention(db, unread_delta=-unread_deleted, history_delta=-deleted)
        db.commit()
    except Exception:
        db.rollback()
        raise
    if frame_jobs:
        notify_committed_frames()
    notify_change()
    return deleted


def record_signal(db, group, camera, signal, *, diagnostics=None):
    if signal.kind not in EVENT_KINDS and signal.active is not False:
        return None  # Unknown signals belong to bounded receiver diagnostics.
    if signal.active is not False and getattr(signal, "time_rejection", None):
        if diagnostics is not None:
            diagnostics["messages_time_rejected"] = diagnostics.get("messages_time_rejected", 0) + 1
        db.rollback()
        return None  # Check the normalized age even if this camera only sends alerts.
    received = now_utc()
    observed_at = getattr(signal, "received_at", None) or received
    from app.services.ai_recording import camera_history_matches_policy, observe_camera_signal
    target_type = "camera" if camera else "camera_device"
    target_id = str(camera["id"]) if camera else group["device_id"]
    name = camera["name"] if camera else " / ".join(c["name"] for c in group["cameras"])[:255]
    identity = [group["device_id"], signal.topic, signal.source]
    if signal.key:
        identity.append(signal.key)
    episode = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    if signal.active is False:
        observe_camera_signal(db, group, camera, signal, received=observed_at)
        # Close pre-upgrade property alarms without changing the new episode's
        # deadline. The end of one object is not the end of all activity.
        changed = False
        pending = event_query(db).filter(AuditEvent.target_type == target_type, AuditEvent.target_id == target_id,
            AuditEvent.event_metadata["episode"].as_string() == episode,
            AuditEvent.event_metadata["alert_episode_until"].as_float().is_(None),
            or_(AuditEvent.event_metadata["active"].as_boolean().is_(True),
                AuditEvent.event_metadata["state_unconfirmed"].as_boolean().is_(True)))
        while True:
            rows = pending.order_by(AuditEvent.created_at, AuditEvent.id).with_for_update().limit(256).all()
            if not rows:
                break
            for row in rows:
                row.event_metadata = {**row.event_metadata, "active": False, "state_unconfirmed": False,
                                      "last_seen_at": received.replace(tzinfo=timezone.utc).isoformat(),
                                      "ended_at": signal.occurred_at.replace(tzinfo=timezone.utc).isoformat()}
            db.flush()
            changed = True
        db.commit()
        if changed:
            notify_change()
        return None
    if signal.initialized or getattr(signal, "operation", None) == "Initialized":
        return None
    owner_id = camera["id"] if camera else min((lens["id"] for lens in group["cameras"]), default=None)
    owner = db.query(Camera).filter(Camera.id == owner_id, Camera.deleted_at.is_(None),
                                   Camera.status != "deleting").populate_existing().with_for_update().first()
    if owner is None or not camera_history_matches_policy(db, group, camera, signal, received=observed_at):
        db.commit()
        return None
    policy = owner.recording_policy or {}
    fingerprint = None
    if signal.camera_at is not None:
        fingerprint = hashlib.sha256(json.dumps(
            [episode, signal.camera_at.isoformat(), signal.kind, getattr(signal, "rule_kind", None),
             getattr(signal, "object_kind", None), sorted(getattr(signal, "object_kinds", ()) or ())],
            separators=(",", ":")).encode()).hexdigest()
    device = None if camera else group["device_id"]
    if episodes.is_replay(owner, source="camera", device=device, fingerprint=fingerprint):
        db.commit()
        return None  # A new ONVIF subscription generation can replay a device stamp.
    observed = observe_camera_signal(db, group, camera, signal, received=observed_at)
    if camera and policy.get("mode") == "events" and not observed:
        db.commit()
        return None  # The same validation prevents stale pulses extending the Recorder window.
    identifier = str(uuid.uuid4())
    admitted = episodes.admit(db, owner, source="camera", at=episodes.epoch(received),
        minutes=episodes.settings_from(policy if camera else None), identifier=identifier,
        device=device, fingerprint=fingerprint, recording_observed=observed)
    if admitted is None or not admitted.opening:
        if diagnostics is not None:
            diagnostics["messages_suppressed"] = diagnostics.get("messages_suppressed", 0) + 1
        db.commit()
        return None
    row = AuditEvent(id=identifier, created_at=received, category=CATEGORY, event_type="camera." + signal.kind,
                     severity="info", message_ru="Событие камеры", message_en="Camera event", target_type=target_type,
                     target_id=target_id, target_name=name, event_metadata={
                         "episode": episode, "topic": signal.topic, "occurred_at": signal.occurred_at.replace(tzinfo=timezone.utc).isoformat(),
                         "camera_at": signal.camera_at.replace(tzinfo=timezone.utc).isoformat() if signal.camera_at else None,
                         "active": signal.active, "initial_state": signal.initialized, "clock_uncertain": signal.clock_uncertain,
                         "source_ambiguous": camera is None, "occurrences": 1,
                         "rule_kind": getattr(signal, "rule_kind", None),
                         "object_kind": getattr(signal, "object_kind", None),
                         "object_kinds": list(getattr(signal, "object_kinds", ()) or filter(None, [getattr(signal, "object_kind", None)])),
                         **admitted.metadata,
                     })
    target, frame_jobs = None, False
    revision = camera.get("revision") if camera else None
    if revision:
        from app.services.camera_event_clock import utc
        from app.services.camera_event_frame_work import expects_archive, stage_archive_frame

        target = min(utc(signal.occurred_at), utc(received))
        row.event_metadata = {**row.event_metadata, "photo_fast": True, "photo_pending": True}
        if expects_archive(db, owner, target):
            frame_jobs = stage_archive_frame(db, camera_id=camera["id"], event_id=identifier, revision=revision,
                                             occurred=target, received=utc(received), segment_minutes=owner.segment_minutes)
    db.add(row)
    db.flush()
    auto_read_new_event(db, row, received)
    touch_attention(db, unread_delta=int((row.event_metadata or {}).get("ai_notify") is not False), history_delta=1, publishing=row)
    from app.services.mobile_push import wake_local
    db.commit()
    if frame_jobs:
        notify_committed_frames()
    notify_change()
    wake_local()
    if target is not None:
        from app.services.camera_event_frames import queue_frame

        queue_frame(camera["id"], row.id, revision, target, received)
    return row.id


def source_disconnected(db, group):
    from app.services.ai_recording import invalidate_camera_signals
    invalidate_camera_signals(db, group)
    ids = [str(c["id"]) for c in group["cameras"]] + [group["device_id"]]
    query = event_query(db).filter(AuditEvent.target_id.in_(ids), AuditEvent.event_metadata["active"].as_boolean().is_(True),
        AuditEvent.event_metadata["alert_episode_until"].as_float().is_(None),
        AuditEvent.event_metadata["origin"].as_string().is_distinct_from(AI_ORIGIN))
    changed = False
    while True:
        rows = query.order_by(AuditEvent.created_at, AuditEvent.id).limit(256).with_for_update().all()
        if not rows:
            break
        for row in rows:
            # Lost observation is neither a confirmed end nor an ongoing alarm.
            row.event_metadata = {**row.event_metadata, "active": None, "state_unconfirmed": True}
        db.flush()
        changed = True
    db.commit()
    if changed:
        notify_change()


def cursor_for(row):
    return row.created_at.isoformat(timespec="microseconds") + "|" + row.id if row else None


def updates_summary(db, user_id, result):
    if "preferences" not in result:
        result["preferences"] = preferences(db, user_id)[0]
    state, count = shared_unread_snapshot(db)
    result["unread_count"] = count
    result["attention_version"] = state["generation"] if state else None
    result["markers_version"] = (state or {}).get("markers_version", "initial")
    return result


def updates(db, user_id, cursor=None, *, include_summary=True):
    if not cursor:
        newest = event_query(db).order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc()).first()
        cursor_value = cursor_for(newest) or now_utc().isoformat(timespec="microseconds") + "|00000000-0000-0000-0000-000000000000"
    else:
        cursor_value = cursor
    result = {"cursor": cursor_value, "items": []}
    if include_summary:
        updates_summary(db, user_id, result)
    if not cursor:
        return result
    stamp, identifier = cursor.split("|", 1)
    cutoff = datetime.fromisoformat(stamp).replace(tzinfo=None)
    query = event_query(db).filter(or_(AuditEvent.created_at > cutoff, (AuditEvent.created_at == cutoff) & (AuditEvent.id > identifier)))
    rows = query.order_by(AuditEvent.created_at.asc(), AuditEvent.id.asc()).limit(20).all()
    if rows:
        if "preferences" not in result:
            result["preferences"] = preferences(db, user_id)[0]
        result["cursor"] = cursor_for(rows[-1])
        ids = [row.id for row in rows]
        read_ids = marked_read_ids(db, user_id, ids)
        automatic = automatic_read_ids(db, user_id, ids)
        context = timezone_context(db)
        for row in rows:
            item = serialize(row, row.id in read_ids)
            item["notify"] = row.id not in automatic and notifications_allowed(result["preferences"], item, context)
            result["items"].append(item)
    return result


def notifications_allowed(preference, event, ctx, *, at=None):
    if event.get("ai") is not None and event["ai"].get("notify_requested") is not True:
        return False
    if not preference.get("notifications", True):
        return False
    if preference.get("camera_ids") is not None and event.get("camera_id") not in preference["camera_ids"]:
        return False
    if preference.get("hours_enabled"):
        # Arrival uses the NAS clock, not a camera's possibly wrong timestamp.
        # Delivery also respects the user's CURRENT quiet hours.
        instant = at or datetime.now(timezone.utc)
        local = instant.replace(tzinfo=timezone.utc).astimezone(ctx.zone) if instant.tzinfo is None else instant.astimezone(ctx.zone)
        schedule = (preference.get("camera_schedules") or {}).get(str(event.get("camera_id")), {}) if preference.get("schedule_mode") == "per_camera" else {}
        minute = local.hour * 60 + local.minute
        start, end = schedule.get("start_minute", preference["start_minute"]), schedule.get("end_minute", preference["end_minute"])
        if start < end and not start <= minute < end:
            return False
        if start > end and not (minute >= start or minute < end):
            return False
    return True


def _current_history_count(db, state):
    count = _stored_history_count(state)
    return count if count is not None else db.execute(select(_history_count_sql(db))).scalar_one()


def _cleanup_batch(db, *, include_legacy=True):
    removed = unread_removed = 0
    frame_jobs = False
    now = now_utc()
    cutoff = now - timedelta(days=RETENTION_DAYS)
    identifiers = event_query(db).with_entities(AuditEvent.id).order_by(AuditEvent.created_at, AuditEvent.id)
    due = {row.id for row in identifiers.filter(AuditEvent.created_at < cutoff).limit(CLEANUP_BATCH_SIZE)}
    if include_legacy:
        due.update(row.id for row in identifiers.filter(
            AuditEvent.event_metadata["topic"].as_string().in_(SERVICE_HISTORY_TOPICS)).limit(CLEANUP_BATCH_SIZE))
    count = _current_history_count(db, attention_metadata(db))
    excess = max(0, count - MAX_EVENTS)
    # Age/topic removals already count towards the cap. Normally no query
    # against the retained history is needed, even at 100,000 rows.
    extra = set()
    if excess > len(due):
        extra = {row.id for row in identifiers.filter(AuditEvent.id.not_in(due)).limit(
            min(excess - len(due), CLEANUP_BATCH_SIZE))}
    ids = due | extra
    if ids:
        rows = event_query(db).filter(AuditEvent.id.in_(ids)).order_by(AuditEvent.created_at, AuditEvent.id).with_for_update().all()
        if extra:
            # Match the writer lock order: event rows, then attention. A
            # concurrent delete may have already cleared part/all of the cap.
            initialize_attention(db)
            count = _current_history_count(db, _lock_attention(db).event_metadata)
            mandatory = [row for row in rows if row.id in due]
            remaining = max(0, count - MAX_EVENTS - len(mandatory))
            rows = mandatory + [row for row in rows if row.id in extra][:remaining]
        unread_removed = len(unread_locked_events(db, rows))
        if rows:
            frame_jobs = stage_deletions(db, rows, now)
            ids = [row.id for row in rows]
            db.query(AuditEvent).filter(AuditEvent.category == READ_CATEGORY, AuditEvent.target_id.in_(ids)).delete(synchronize_session=False)
            removed = event_query(db).filter(AuditEvent.id.in_(ids)).delete(synchronize_session=False)
    db.query(AuditEvent).filter(AuditEvent.category == READ_CATEGORY, AuditEvent.id != ATTENTION_STATE_ID,
        AuditEvent.event_type != SHARED_ACK,
        AuditEvent.created_at < cutoff).delete(synchronize_session=False)
    if removed:
        touch_attention(db, unread_delta=-unread_removed, history_delta=-removed)
    db.commit()
    if frame_jobs:
        notify_committed_frames()
    return removed


def cleanup_history(db, *, include_legacy=True):
    # A five-minute sweep can receive up to 64 * 120 * 5 events. Draining only
    # one 2,000-row batch could never catch up. Bounded batches cover that
    # maximum without a single large transaction or touching any video.
    removed = 0
    for _ in range(24):
        count = _cleanup_batch(db, include_legacy=include_legacy)
        removed += count
        if not count:
            break
    return removed
