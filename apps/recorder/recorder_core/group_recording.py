"""One recording window across authenticated camera and local AI activity."""
from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite

from .event_recording import Decision, timestamp
from .linked_recording import cutoff

GROUP_TRIGGER_HORIZON = 12  # same budget as the archive's late-start lookup


@dataclass(frozen=True)
class GroupSettings:
    revision: int
    before: int
    after: int
    changed_at: float


def group_config(value):
    if not isinstance(value, dict) or value.get("enabled") is not True:
        return None
    revision = value.get("revision")
    before, after = value.get("prebuffer_seconds"), value.get("postrecord_minutes")
    changed_at = timestamp(value.get("changed_at"))
    if (type(revision) is not int or revision < 1 or type(before) is not int or not 0 <= before <= 120
            or type(after) is not int or not 1 <= after <= 5 or changed_at is None or not isfinite(changed_at)):
        return None
    return GroupSettings(revision, before, after * 60, changed_at)


def source_activity(row, observation, now):
    if not row.enabled or getattr(row, "deleted_at", None) is not None or getattr(row, "status", None) == "deleting":
        return None
    if observation is not None:
        pulse = observation.activity
    else:
        if row.protocol != "onvif" or not row.events_enabled or not row.event_receiver_current:
            return None
        state = row.recording_signal_state if isinstance(row.recording_signal_state, dict) else {}
        policy = getattr(row, "recording_policy", None) or {}
        revision = policy.get("revision", 0)
        channel = state.get("channel") or {}
        if (state.get("source") != "camera" or state.get("policy_revision") != revision
                or channel.get("policy_revision") != revision or not channel.get("generation")
                or channel["generation"] != state.get("source_generation")
                or state.get("source_confirmed") is not True):
            return None
        pulse = timestamp(state.get("last_activity_at"))
    return pulse if (type(pulse) in (int, float) and isfinite(pulse)
                     and (timestamp(cutoff(row)) or 0) < pulse <= now) else None


def source_triggers(row, observation, now, pulse):
    """Exact event openings; routine progress only extends the group window."""
    if pulse is None:
        return []
    source = "ai" if observation is not None else "camera"
    openings = (getattr(observation, "recent_event_starts", ()) if observation is not None
                else (row.recording_signal_state.get("recording_event_opened_at"),))
    floor = max(timestamp(cutoff(row)) or 0, now - GROUP_TRIGGER_HORIZON)
    return [(stamp, row.id, source) for stamp in openings
            if type(stamp) in (float, int) and floor < stamp <= pulse]


@dataclass
class GroupWindow:
    settings: GroupSettings | None = None
    last_activity: float = 0
    started_at: float | None = None
    until: float | None = None
    deadline: float = 0
    extended: bool = False
    started_source: tuple[int, str] | None = None
    recent_triggers: set[tuple[float, int, str]] = field(default_factory=set)

    def active(self, clock):
        return self.settings is not None and self.deadline > clock

    def reconcile(self, settings, pulses, *, now, clock, boot, sources=None, camera_triggers=()):
        if self.settings != settings:
            self.settings = settings
            self.last_activity = max(boot, settings.changed_at) if settings else 0
            self.started_at = self.until = None
            self.started_source = None
            self.deadline = 0
            self.extended = False
            self.recent_triggers.clear()
        if settings is None:
            return
        for pulse in sorted(set(pulses)):
            if not self.last_activity < pulse <= now:
                continue
            self.last_activity = pulse
            until = pulse + settings.after
            if until <= now:
                continue
            # If two sources trigger within one poll, anchor prebuffer to the
            # first accepted activity, and extend from the latest one.
            self.extended = self.until is not None and pulse <= self.until
            if not self.extended:
                self.started_at = pulse
                self.started_source = (sources or {}).get(pulse)
                self.recent_triggers.clear()
            self.until = until
            self.deadline = max(self.deadline, clock + until - now) if self.extended else clock + until - now
        if self.started_at is None or not self.active(clock):
            self.recent_triggers.clear()
            return
        floor = now - GROUP_TRIGGER_HORIZON
        # Separate episode timing from identity. Equal timestamps from two
        # cameras extend time once, but both cameras can prove their own event.
        self.recent_triggers = {entry for entry in (*self.recent_triggers, *camera_triggers)
                                if floor < entry[0] and self.started_at <= entry[0] <= now}

    @property
    def episode_key(self):
        return (self.settings.revision, self.started_at) if self.settings and self.started_at is not None else None

    def triggers_for(self, camera_id):
        return tuple(sorted((stamp, source) for stamp, camera, source in self.recent_triggers if camera == camera_id))

    def writer_triggers(self, row, *, episode_key, writer_started, saved=()):
        if episode_key is None or episode_key != self.episode_key or writer_started is None:
            return ()
        floor = max(timestamp(cutoff(row)) or 0, writer_started - GROUP_TRIGGER_HORIZON)
        return tuple(item for item in self.triggers_for(row.id)
                     if floor < item[0] <= writer_started + GROUP_TRIGGER_HORIZON and item not in saved)

    def decision(self, fallback, clock):
        if fallback is not None and fallback.request == "emergency":
            return fallback
        health = fallback.source_status if fallback else "group_waiting"
        return (Decision("group", health, self.until, self.extended)
                if self.active(clock) else Decision(None, health))


def group_buffer_policy(policy, before, *, ai):
    # Keep the configured AI input profile. A non-buffered camera can contribute
    # history only if its assigned recording stream is kept warm while armed.
    profile = policy["profile"]
    if not ai and before == 0:
        profile = "economical"
    elif profile not in {"balanced", "full_quality"}:
        profile = "full_quality"
    return {**policy, "profile": profile, "prebuffer_seconds": before}
