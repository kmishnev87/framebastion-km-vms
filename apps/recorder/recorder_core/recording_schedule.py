"""Evaluate weekly recording windows on the NAS clock, without an event trigger."""
from datetime import datetime

from recorder_core.ai_rules import window_open
from recorder_core.event_recording import Decision
from recorder_core.segment_time import recording_zone


def schedule_policy(row):
    policy = getattr(row, "recording_policy", None)
    return policy if isinstance(policy, dict) and policy.get("mode") == "scheduled" else None


def valid_windows(schedule):
    windows = schedule.get("windows") if isinstance(schedule, dict) else None
    if not isinstance(windows, list) or not 1 <= len(windows) <= 14:
        return ()
    for window in windows:
        if not isinstance(window, dict):
            return ()
        start, end, days = (window.get(key) for key in ("start", "end", "days"))
        if (not all(type(value) is int and 0 <= value < 1440 for value in (start, end))
                or (start == end and start != 0) or not isinstance(days, list) or not 1 <= len(days) <= 7
                or not all(type(day) is int and 1 <= day <= 7 for day in days) or len(set(days)) != len(days)):
            return ()
    return windows


def is_open(windows, zone, now):
    if not windows:
        return False
    try:
        local = datetime.fromtimestamp(now, zone)
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    return any(window_open(window, local) for window in windows)


def notification_gate(row, policy):
    if policy.get("mode") != "scheduled":
        return None
    schedule = policy.get("schedule")
    if isinstance(schedule, dict) and schedule.get("alerts") == "always":
        return None
    windows = valid_windows(schedule) if isinstance(schedule, dict) and schedule.get("alerts") == "schedule" else ()
    zone = recording_zone(getattr(row, "analysis_timezone", None))
    return lambda captured: is_open(windows, zone, captured)


def schedule_decision(row, policy, now):
    if policy.get("schema_version") == 1 and policy.get("profile") == "none":
        if is_open(valid_windows(policy.get("schedule")), recording_zone(getattr(row, "analysis_timezone", None)), now):
            return Decision("continuous", "schedule")
    return Decision(None, "schedule")
