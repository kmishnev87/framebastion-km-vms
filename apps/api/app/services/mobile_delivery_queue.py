"""Sparse, per-phone exceptions to the normal sequential delivery cursor.

Only deferred IDs live here. Event contents, permissions and attachment state
are always taken from current history, never from a saved push payload.
"""
from datetime import datetime, timedelta, timezone

from app.models.workspace_layout import UserWorkspaceLayout

PREFIX = "push_queue:"
NORMAL_AGE = timedelta(minutes=10)
CRITICAL = {"fire", "tamper"}
BATCH = 48  # bounded history scan; also fits one encrypted UUID summary


def occurred_at(event):
    stamp = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
    return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp


def overdue(event, now):
    return event["kind"] not in CRITICAL and now - occurred_at(event) > NORMAL_AGE


def get(db, device):
    return db.query(UserWorkspaceLayout).filter_by(
        user_id=device.user_id, workspace_key=PREFIX + device.device_id).first()


def configure(db, device, summaries=False, *, reset=False):
    row = get(db, device)
    if row is not None and not device.enabled:
        db.delete(row)
    elif device.enabled:
        queue = Pending(db, device, row)
        if reset:
            queue.items.clear()
        queue.summaries = summaries
        queue.save()


class Pending:
    def __init__(self, db, device, row):
        self.db = db
        self.device = device
        self.row = row
        layout = (row.layout if row else None) or {}
        self.items = dict(layout.get("items", {}))
        self.summaries = layout.get("summaries") is True

    def save(self):
        if not self.items and not self.summaries:
            if self.row is not None:
                self.db.delete(self.row)
            return
        if self.row is None:
            self.row = UserWorkspaceLayout(user_id=self.device.user_id, workspace_key=PREFIX + self.device.device_id,
                                           layout_version=1)
            self.db.add(self.row)
        self.row.layout = {"items": dict(self.items), "summaries": self.summaries}

    def hold(self, identifier, due):
        # A ready-photo wake may release a zero-attempt hold before its timer.
        self.items.setdefault(identifier, [due.isoformat(), 0])

    def retry(self, identifier, now):
        failures = min(20, self.items.get(identifier, [None, 0])[1] + 1)
        delay = min(300, 30 * 2 ** min(failures - 1, 4))
        self.items[identifier] = [(now + timedelta(seconds=delay)).isoformat(), failures]

    def due(self, now, defer):
        result = []
        next_retry = None
        for identifier, (stamp, failures) in self.items.items():
            at = datetime.fromisoformat(stamp)
            if not failures or at <= now:
                result.append((stamp, identifier))
            elif next_retry is None or at < next_retry:
                next_retry = at
        if next_retry and defer:
            defer(next_retry)
        return [identifier for _, identifier in sorted(result)[:BATCH]]
