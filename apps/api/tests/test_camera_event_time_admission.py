"""Check timing before history, recording and snapshot work are published."""
from datetime import datetime, timedelta, timezone

import pytest

from app.models import AuditEvent, Camera
from app.services import camera_event_frames as frames, camera_events as events
from app.services.camera_event_clock import reference_clock, reply_clock
from app.services.camera_event_frame_work import archive_frame_id
from app.services.camera_events_worker import camera_receiving_revision, signal_after_pause
from app.services.onvif_events import parse_notification
from test_ai_recording_foundation import env  # noqa: F401
from test_camera_alert_episodes import receiving_env, save  # noqa: F401
from test_camera_events_stage172 import notification


def at(seconds):
    return timedelta(seconds=seconds)


def parse(at_device, receipt, *, device_now=None, reference=None):
    clock = reply_clock(device_now, receipt - at(20), receipt, 20, 100, reference=reference)
    message = notification(stamp=at_device.isoformat() if at_device is not None else "invalid-time")
    return parse_notification(message, receipt, frame_clock=clock)


def group_for(db):
    camera = db.get(Camera, 1)
    lens = {"id": 1, "name": camera.name, "events_enabled": True, "revision": camera_receiving_revision(camera)}
    return {"device_id": "clock-fixture", "recording_generation": "first-subscription", "cameras": [lens]}, lens


def submit(db, signal, group, lens, diagnostics=None):
    return events.record_signal(db, group, lens, signal, diagnostics=diagnostics)


@pytest.mark.parametrize("skew", [-35, 35])
def test_skew_is_corrected_before_admission_and_shared_by_recording_history_and_still(receiving_env, monkeypatch, skew):
    client, factory = receiving_env
    assert save(client, "events").status_code == 200
    occurrence = datetime.now(timezone.utc) + at(5)
    receipt = occurrence + at(4)
    device_now = receipt + at(skew)
    parsed = parse(occurrence + at(skew), receipt, device_now=device_now)
    queued = []
    monkeypatch.setattr(events, "now_utc", lambda: receipt.replace(tzinfo=None) + at(.2))
    monkeypatch.setattr(frames, "queue_frame", lambda *args: queued.append(args))
    with factory() as db:
        group, lens = group_for(db)
        # A camera ahead of the NAS must not move an old signal past a pause.
        cutoff = {**lens, "recording_cutoff_at": (occurrence + at(.5)).isoformat()}
        assert not signal_after_pause(group, cutoff, parsed, occurrence - at(5))
        identifier = submit(db, parsed, group, lens)
        data = db.get(AuditEvent, identifier).event_metadata
        state = db.get(Camera, 1).recording_signal_state
        work = db.get(AuditEvent, archive_frame_id(identifier)).event_metadata
        assert datetime.fromisoformat(data["occurred_at"]) == occurrence
        assert datetime.fromisoformat(data["camera_at"]) == occurrence + at(skew)
        assert datetime.fromisoformat(state["last_activity_at"]) == receipt
        assert datetime.fromisoformat(work["occurred"]) == occurrence
        assert data["photo_fast"] is True and not data["clock_uncertain"]
        assert queued[0][3] == occurrence
        # The raw stamp is still the replay fingerprint across subscriptions.
        monkeypatch.setattr(events, "now_utc", lambda: (receipt + at(10)).replace(tzinfo=None))
        replay = parse(occurrence + at(skew), receipt + at(10), device_now=device_now + at(10))
        assert submit(db, replay, {**group, "recording_generation": "new-subscription"}, lens) is None
        assert len(queued) == events.event_query(db).count() == 1


@pytest.mark.parametrize("case", ["unstamped", "no_calibration", "clock_step"])
def test_receipt_fallback_always_queues_fast_and_durable_photo_work(receiving_env, monkeypatch, case):
    client, factory = receiving_env
    assert save(client, "events").status_code == 200
    receipt = datetime.now(timezone.utc) + at(5)
    device = receipt + at(8)
    if case == "unstamped":
        signal = parse(None, receipt, device_now=device)
    elif case == "no_calibration":
        signal = parse(receipt + at(35), receipt)
    else:
        reference = reference_clock(receipt + at(3), receipt, receipt, 0, 95)
        signal = parse(device, receipt, device_now=device, reference=reference)
    queued = []
    monkeypatch.setattr(events, "now_utc", lambda: receipt.replace(tzinfo=None))
    monkeypatch.setattr(frames, "queue_frame", lambda *args: queued.append(args))
    with factory() as db:
        group, lens = group_for(db)
        identifier = submit(db, signal, group, lens)
        data = db.get(AuditEvent, identifier).event_metadata
        work = db.get(AuditEvent, archive_frame_id(identifier)).event_metadata
        assert data["clock_uncertain"] and data["photo_fast"] and data["photo_pending"]
        assert datetime.fromisoformat(data["occurred_at"]) == receipt
        assert datetime.fromisoformat(work["occurred"]) == receipt == queued[0][3]


@pytest.mark.parametrize("case", ["stale_corrected", "stale_clock_step", "genuinely_future"])
def test_known_invalid_age_does_not_send_alert_or_stage_work_even_in_continuous_mode(receiving_env, monkeypatch, case):
    client, factory = receiving_env
    assert save(client, "continuous").status_code == 200
    receipt = datetime.now(timezone.utc)
    device = receipt + at(35)
    reference = reference_clock(receipt + at(25), receipt, receipt, 0, 95) if case == "stale_clock_step" else None
    stamp = device + at(30) if case == "genuinely_future" else device - at(75)
    signal = parse(stamp, receipt, device_now=device, reference=reference)
    assert signal.time_rejection == ("future" if case == "genuinely_future" else "stale")
    monkeypatch.setattr(frames, "queue_frame", lambda *args: pytest.fail("rejected event queued a photo"))
    with factory() as db:
        group, lens = group_for(db)
        counters = {}
        assert submit(db, signal, group, lens, counters) is None
        assert counters == {"messages_time_rejected": 1}
        assert events.event_query(db).count() == 0
