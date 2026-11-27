from datetime import datetime, timedelta, timezone

from app.services.event_workspace_playback import choose_event_files


T = datetime(2026, 11, 23, 10, 30, 0, 500000)


def interval(identity, start, end, root="archive-a"):
    return {"segment_id": identity, "archive_root_id": root,
            "file_start": (T + timedelta(seconds=start)).replace(tzinfo=timezone.utc).isoformat(),
            "file_end": (T + timedelta(seconds=end)).isoformat(), "offset_sec": 0}


def lookup_from(files):
    def lookup(instant):
        for file, start, end in files:
            if start <= (instant - T).total_seconds() < end:
                return {**file, "offset_sec": (instant - T).total_seconds() - start}
    return lookup


def test_playback_leads_event_by_five_seconds_across_archive_roots():
    previous, current = interval(13, -8, -1), interval(14, -1, 20, "archive-b")
    start, files = choose_event_files(T, current, lookup_from([(previous, -8, -1), (current, -1, 20)]))
    assert start == T - timedelta(seconds=5)
    assert [(file["segment_id"], file["archive_root_id"], file["offset_sec"]) for file in files] == [
        (13, "archive-a", 3), (14, "archive-b", 0),
    ]


def test_unrelated_previous_footage_is_skipped_when_there_is_a_real_gap():
    previous, current = interval(13, -8, -2), interval(14, -1, 20)
    start, files = choose_event_files(T, current, lookup_from([(previous, -8, -2), (current, -1, 20)]))
    assert start == T - timedelta(seconds=1)
    assert files == [current]


def test_available_partial_lead_is_used_when_exact_five_seconds_is_empty():
    other, previous, current = interval(12, -4.5, -4), interval(13, -3, -1), interval(14, -1, 20)
    lookup = lookup_from([(other, -4.5, -4), (previous, -3, -1), (current, -1, 20)])
    start, files = choose_event_files(T, current, lookup,
        lambda a, b: [T-timedelta(seconds=4.5), T-timedelta(seconds=3)])
    assert start == T - timedelta(seconds=3)
    assert [file["segment_id"] for file in files] == [13, 14]
