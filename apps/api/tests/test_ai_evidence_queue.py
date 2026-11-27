from types import SimpleNamespace

from recorder_core import ai_event_outbox as outbox


def test_evidence_survives_a_short_burst_within_the_byte_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(outbox, "MAX_QUEUED_EVIDENCE_BYTES", 6)
    sender = outbox.AiEventOutbox(tmp_path)
    sender.thread = object()
    for camera in range(1, 8):
        frame = SimpleNamespace(camera=camera, captured=10.0, data=b"x", extra=b"")
        sender.offer(frame, 1, [("presence", "presence", ("person",))])
    assert sender.queued_evidence_bytes == 6
    entries = [sender.queue.get_nowait() for _ in range(7)]
    assert [item[0][0] for item in entries] == list(range(1, 8))
    assert [item[-1].camera for item in entries[:-1]] == list(range(1, 7))
    assert entries[-1][-1] is None  # Metadata remains queued when evidence is over budget.
