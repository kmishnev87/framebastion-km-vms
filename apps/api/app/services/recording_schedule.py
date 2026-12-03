"""Weekly local-time policy shared by the two notification ingestion paths."""
from app.services.timezone_contract import storage_utc_to_system, timezone_context


def schedule_configured(camera):
    policy = getattr(camera, "recording_policy", None)
    return isinstance(policy, dict) and policy.get("mode") == "scheduled"


def window_open(window, local):
    day = local.isoweekday()
    minute = local.hour * 60 + local.minute
    start, end, days = window["start"], window["end"], window["days"]
    if start == end:
        return start == 0 and day in days
    if start < end:
        return day in days and start <= minute < end
    return (day in days and minute >= start) or ((day - 2) % 7 + 1 in days and minute < end)


def alerts_allowed(db, policy, occurred):
    if policy.get("mode") != "scheduled":
        return True
    schedule = policy.get("schedule")
    if not isinstance(schedule, dict):
        return False
    if schedule.get("alerts") == "always":
        return True
    if schedule.get("alerts") != "schedule":
        return False
    return recording_window_open(db, policy, occurred)


def recording_window_open(db, policy, occurred):
    schedule = policy.get("schedule")
    if policy.get("mode") != "scheduled" or not isinstance(schedule, dict):
        return False
    windows = schedule.get("windows")
    if occurred is None or not isinstance(windows, list) or not 1 <= len(windows) <= 14:
        return False
    local = storage_utc_to_system(occurred, timezone_context(db))
    try:
        return any(window_open(window, local) for window in windows)
    except (AttributeError, KeyError, TypeError):
        return False  # A malformed restored policy cannot open the gate.
