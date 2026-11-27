"""One authoritative UTC interval for a recorded media segment."""
from datetime import datetime, timedelta

from sqlalchemy import DateTime, case, cast, false, func, literal_column
from sqlalchemy.orm import Session

from app.models.recording import RecordingSegment, postgres_segment_end_expression, postgres_segment_interval_expression


def segment_end(segment: RecordingSegment) -> datetime | None:
    if not segment.started_at:
        return None
    if segment.ended_at and segment.ended_at > segment.started_at:
        return segment.ended_at
    if segment.duration_sec and segment.duration_sec > 0:
        return segment.started_at + timedelta(seconds=int(segment.duration_sec))
    # Completed bookkeeping does not imply that video lasted until that time.
    return None


def segment_interval(segment: RecordingSegment) -> tuple[datetime, datetime] | None:
    end = segment_end(segment)
    return (segment.started_at, end) if end is not None else None


def segment_end_sql(db: Session):
    if db.get_bind().dialect.name == "sqlite":
        duration_end = func.strftime(
            "%Y-%m-%d %H:%M:%f", RecordingSegment.started_at,
            func.printf("+%d seconds", RecordingSegment.duration_sec),
        )
    else:
        return postgres_segment_end_expression()
    return case(
        (RecordingSegment.ended_at > RecordingSegment.started_at, RecordingSegment.ended_at),
        (RecordingSegment.duration_sec > 0, duration_end),
        else_=None,
    )


def indexed_segment_overlap(db: Session, start: datetime, end: datetime, *, point: bool = False):
    """A PostgreSQL predicate which matches the archive's half-open GiST index."""
    if db.get_bind().dialect.name != "postgresql":
        return None
    stored = postgres_segment_interval_expression()
    start_utc = cast(start, DateTime())
    if point:
        return stored.bool_op("@>")(start_utc)
    if end <= start:
        return false()
    requested = func.tsrange(start_utc, cast(end, DateTime()), literal_column("'[)'"))
    return stored.bool_op("&&")(requested)
