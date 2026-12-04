"""Persist unfinished timeline jobs in a state older workers cannot claim.

No schema change. A finished timeline ZIP is an ordinary saved ZIP to an
older runtime. Older clients never receive the private queue state names.
"""

PORTABLE_FORMAT = "portable"
PORTABLE_MODE = "chronology"
_PREFIX = "pt_"
_PRIVATE = frozenset({"queued", "scheduled", "running", "rendering", "cancelling", "cancelled", "failed", "interrupted"})


def encoded_status(status: str, *, portable: bool) -> str:
    return _PREFIX + status if portable and status in _PRIVATE else status


def job_status(job, status: str) -> str:
    return encoded_status(status, portable=getattr(job, "format_hint", None) == PORTABLE_FORMAT)


def decoded_status(status: str) -> str:
    if isinstance(status, str) and status.startswith(_PREFIX) and status[len(_PREFIX):] in _PRIVATE:
        return status[len(_PREFIX):]
    return status


def stored_statuses(*statuses: str) -> tuple[str, ...]:
    return (*statuses, *(encoded_status(status, portable=True) for status in statuses if status in _PRIVATE))
