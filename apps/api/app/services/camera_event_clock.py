"""Relate ONVIF event time to NAS video time without moving either clock."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


_MAX_OFFSET = timedelta(minutes=5)
_SECONDS_PRECISION = timedelta(seconds=1)
_CLOCK_STEP = timedelta(seconds=2)
_REFERENCE_LIFETIME = 180


def utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class ReplyClock:
    """CurrentTime is stamped when the camera returns a PullMessages reply."""

    received: datetime
    offset: timedelta | None
    sampled: float


def _device_offset(device_time, at):
    if not isinstance(device_time, datetime):
        return None
    try:
        result = at - utc(device_time)
        return result if abs(result) <= _MAX_OFFSET else None
    except (ValueError, OverflowError):
        return None


def reference_clock(device_time, started, received, elapsed, sampled):
    """Short, already performed subscription/renewal requests bound the clock error."""
    started, received = utc(started), utc(received)
    if elapsed > 1 or abs((received - started).total_seconds() - elapsed) > .5:
        return None
    offset = _device_offset(device_time, started + (received - started) / 2)
    return ReplyClock(received, offset, sampled) if offset is not None else None


def reply_clock(device_time, started, received, elapsed, sampled, previous=None, reference=None):
    """Use the end of a long poll, not the middle of the time spent waiting."""
    started, received = utc(started), utc(received)
    if abs((received - started).total_seconds() - elapsed) > .5:
        return ReplyClock(received, None, sampled)  # NAS wall clock stepped during the poll.
    offset = _device_offset(device_time, received)
    if (reference is not None and reference.offset is not None
            and 0 <= sampled - reference.sampled <= _REFERENCE_LIFETIME):
        if offset is not None and abs(offset - reference.offset) > _CLOCK_STEP:
            # Transport stalled, the camera clock stepped, or the reply is
            # wrong. Do not mistake that extra wait for a new clock offset.
            return ReplyClock(received, None, sampled)
        if device_time is None or offset is not None:
            return ReplyClock(received, reference.offset, sampled)
    if device_time is None:
        return None
    if offset is None:
        return ReplyClock(received, None, sampled)
    if (previous is not None and previous.offset is not None
            and 0 <= sampled - previous.sampled <= _REFERENCE_LIFETIME
            and abs(offset - previous.offset) > _CLOCK_STEP):
        # A queued event may have been stamped on the old clock. Let the next
        # normal reply establish a new reference instead of shifting this batch.
        return ReplyClock(received, None, sampled)
    return ReplyClock(received, offset, sampled)


def frame_moment(camera_at, received, clock=None):
    """Return (NAS time to search, usable for indexed video).

    For unstamped notifications, use NAS receipt for every evidence source.
    Do not seek by a materially different, uncalibrated camera clock.
    """
    received = utc(received)
    if camera_at is None:
        return received, True
    try:
        camera_at = utc(camera_at)
        if clock is not None:
            if clock.offset is None:
                return None, False
            target = camera_at + clock.offset
            reference = clock.received
            max_age = None  # A calibrated delayed alarm can still match retained footage.
        else:
            target, reference, max_age = camera_at, received, _SECONDS_PRECISION
    except (ValueError, OverflowError):
        return None, False
    age = reference - target
    if age < -_SECONDS_PRECISION or max_age is not None and age > max_age:
        return None, False
    # Whole-second device time can put a genuine event fractionally ahead of
    # the response. A frame before this NAS-side boundary is never selected.
    return min(target, reference, received), True
