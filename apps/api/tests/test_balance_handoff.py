"""Packet-level regression for the Recorder's bounded Sub-to-Main cutover."""
import itertools
import math
import subprocess
from hashlib import sha256
from threading import Event
from types import SimpleNamespace

import pytest

from recorder_core import event_buffer as media


def packets(feed, start, end):
    video = [(start + i / 25, True, i % 25 == 0) for i in range(math.ceil((end - start) * 25))]
    audio = [(start + i * 1024 / 48000, False, False) for i in range(math.ceil((end - start) * 48000 / 1024))]
    samples = []
    for number, (stamp, is_video, key) in enumerate(sorted(video + audio, key=lambda p: (p[0], not p[1])), 1):
        sample = media.Sample(number, SimpleNamespace(size=300), stamp, 1 / 25 if is_video else 1024 / 48000,
                              is_video, key, stamp)
        feed.pool.append(feed, sample)
        if is_video:
            feed.latest_at = stamp + sample.span
        samples.append(sample)
    return samples


@pytest.mark.parametrize("seconds,main_ready_after", [(4, 0), (20, 0), (20, 2), (20, None)])
def test_balanced_writer_preserves_sub_until_retained_main_key(monkeypatch, seconds, main_ready_after):
    event_at = 100.0
    pool = media.PacketBudget()
    sub = media.Feed(pool, 1, "synthetic-sub", "tcp", "sub", seconds, None)
    main = media.Feed(pool, 1, "synthetic-main", "tcp", "main", 0, None)
    sub_data = packets(sub, event_at - seconds, event_at + 2)
    monkeypatch.setattr(main, "ensure", lambda: None)
    monkeypatch.setattr(media.time, "time", lambda: event_at + 2)
    monkeypatch.setattr(media.time, "monotonic", lambda: 1.0)
    parts = []

    class Part:
        def __init__(self, _pattern, role, sample, _templates, _zone):
            assert sample.key
            self.role, self.start, self.end = role, sample.at, sample.at
            self.samples = []
            parts.append(self)

        def write(self, sample):
            self.samples.append(sample)
            if sample.video:
                self.end = max(self.end, sample.at + sample.span)

        def close(self):
            pass

    class Stop:
        ticks = 0

        def is_set(self):
            return self.ticks >= 10

        def wait(self, _seconds):
            self.ticks += 1
            if self.ticks == main_ready_after:
                packets(main, event_at, event_at + 2)

    monkeypatch.setattr(media, "Part", Part)
    if main_ready_after == 0:
        packets(main, event_at, event_at + 2)
    writer = media.BufferedWriter.__new__(media.BufferedWriter)
    writer.inputs = SimpleNamespace(seconds=seconds, primary=sub, second=main, warm=True,
                                    written_end=0.0, select_analysis=lambda _: None)
    writer.part = writer.feed = writer.failure = None
    writer.serial = writer.cursor = writer.written_end = 0
    writer.pattern, writer.segment_seconds, writer.signal_at = None, 7, event_at
    writer.zone = media.recording_zone("Asia/Yekaterinburg")
    writer.stop, writer.aborted = Stop(), Event()
    writer._run()

    assert writer.exit_code == 0, writer.failure
    assert parts[0].start == event_at - seconds
    if main_ready_after is None:
        assert {part.role for part in parts} == {"sub"}
        cutoff = event_at + 2
    else:
        main_parts = [part for part in parts if part.role == "main"]
        assert main_parts
        cutoff = main_parts[0].start
        assert cutoff >= event_at
    saved_sub = list(itertools.chain.from_iterable(part.samples for part in parts if part.role == "sub"))
    assert [sample.number for sample in saved_sub] == [sample.number for sample in sub_data if sample.at < cutoff]
    assert all(part.end - part.start <= 8 for part in parts)


def test_handoff_tail_waits_for_both_tracks_and_retains_references():
    feed = media.Feed(media.PacketBudget(), 1, "sub", "tcp", "sub", 5)
    feed.streams = {0: SimpleNamespace(type="video"), 1: SimpleNamespace(type="audio")}
    data = [
        # number, presentation time, decode time, video, key
        (1, 1.00, 0.80, True, True),
        (2, 1.30, 0.90, True, False),  # reference for a B-frame still below 1.15
        (3, 1.10, 1.00, True, False),
        (4, 1.20, 1.10, True, False),
        (5, 1.50, 1.20, True, False),
        (6, 1.14, 1.14, False, False),  # interleaved after the video reaches its horizon
        (7, 1.16, 1.16, False, False),
    ]
    for i, at, dts, video, key in data:
        feed.pool.append(feed, media.Sample(i, SimpleNamespace(size=300), at, 0.02, video, key, dts))
        if i < 7:
            assert feed.handoff_tail(feed.serial, 1, 1.15) is None
    assert feed.handoff_tail(feed.serial, 1, 1.15) == media.HandoffTail(6, 3, 1.15)
    assert feed.handoff_tail(feed.serial + 1, 1, 1.15) is None


def test_handoff_tail_stalled_or_beyond_bounded_lookahead(monkeypatch):
    feed = media.Feed(media.PacketBudget(), 1, "sub", "tcp", "sub", 5)
    for i, at in enumerate([1.0, 1.3, 1.1], 1):
        # Unusable decode timestamps are not a progress watermark.
        feed.pool.append(feed, media.Sample(i, SimpleNamespace(size=300), at, .10, True, i == 1))
    assert feed.handoff_tail(feed.serial, 1, 1.15) is None
    assert feed.handoff_tail(feed.serial, 1, 1.15, input_stalled=True) == media.HandoffTail(3, 3, 1.15)
    monkeypatch.setattr(media, "HANDOFF_TAIL_PACKETS", 2)
    assert feed.handoff_tail(feed.serial, 1, 1.15, input_stalled=True) is None


def test_audio_timeout_drains_available_audio_but_never_waives_video_or_scan_limits(monkeypatch):
    feed = media.Feed(media.PacketBudget(), 1, "sub", "tcp", "sub", 5)
    feed.streams = {0: SimpleNamespace(type="video"), 1: SimpleNamespace(type="audio")}
    data = [
        (1.00, .80, True, True),
        (1.30, .90, True, False),  # reference for the earlier presentation at 1.10
        (1.10, 1.00, True, False),
        (1.50, 1.20, True, False),  # now certain that video crossed the cut
        (1.14, 1.14, False, False),  # retained AAC arrives after the video watermark
    ]
    for i, (at, dts, video, key) in enumerate(data, 1):
        feed.pool.append(feed, media.Sample(i, SimpleNamespace(size=300), at, .02, video, key, dts))
        if i <= 3:
            assert feed.handoff_tail(feed.serial, 1, 1.15, audio_wait_expired=True) is None
    assert feed.handoff_tail(feed.serial, 1, 1.15) is None
    assert feed.handoff_tail(feed.serial, 1, 1.15, audio_wait_expired=True) == media.HandoffTail(5, 3, 1.15)
    monkeypatch.setattr(media, "HANDOFF_TAIL_PACKETS", 3)
    assert feed.handoff_tail(feed.serial, 1, 1.15, audio_wait_expired=True) is None


@pytest.mark.parametrize("case,switched_at", [("missing", 3), ("resumed", 2), ("main_reconnected", 3)])
def test_balanced_audio_wait_is_bounded_without_losing_precut_audio(monkeypatch, case, switched_at):
    pool = media.PacketBudget()
    sub = media.Feed(pool, 1, "sub", "tcp", "sub", 5)
    main = media.Feed(pool, 1, "main", "tcp", "main", 0)
    sub.streams = {0: SimpleNamespace(type="video"), 1: SimpleNamespace(type="audio")}
    main.streams = {0: SimpleNamespace(type="video")}
    monkeypatch.setattr(main, "ensure", lambda: None)
    parts, selected = [], []

    def append(feed, stamp, *, video=True, key=False):
        feed.sequence += 1
        pool.append(feed, media.Sample(feed.sequence, SimpleNamespace(size=300), stamp, .1, video, key, stamp))
        if video:
            feed.latest_at, feed.last_progress = stamp + .1, max(0, stamp - 100)

    for tick in range(-50, 1):
        stamp = 100 + tick / 10
        append(sub, stamp, key=tick % 10 == 0)
        if tick < 0:
            append(sub, stamp, video=False)
    append(main, 100, key=True)

    class Clock:
        ticks = 0

        def is_set(self):
            return self.ticks >= 65

        def wait(self, _delay):
            self.ticks += 1
            stamp = 100 + self.ticks / 10
            key = self.ticks % 10 == 0
            append(sub, stamp, key=key)
            if self.ticks == 20:
                if case == "main_reconnected":
                    pool.clear(main)
                    main.serial += 1
                if case == "resumed":
                    append(sub, 99.98, video=False)
                    append(sub, 100.00, video=False)
            append(main, stamp, key=key)

    class Part:
        def __init__(self, _pattern, role, sample, _templates, _zone):
            self.role, self.start, self.end = role, sample.at, sample.at
            self.samples = []
            parts.append(self)

        def write(self, sample):
            self.samples.append(sample)
            if sample.video:
                self.end = max(self.end, sample.at + sample.span)

        def close(self):
            pass

    clock = Clock()
    monkeypatch.setattr(media, "Part", Part)
    monkeypatch.setattr(media.time, "time", lambda: 100 + clock.ticks / 10)
    monkeypatch.setattr(media.time, "monotonic", lambda: clock.ticks / 10)
    writer = media.BufferedWriter.__new__(media.BufferedWriter)
    writer.inputs = SimpleNamespace(seconds=5, primary=sub, second=main, warm=True, written_end=0.0,
                                    select_analysis=lambda feed: selected.append((feed.role, clock.ticks / 10)))
    writer.part = writer.feed = writer.failure = None
    writer.serial = writer.cursor = writer.written_end = 0
    writer.pattern, writer.segment_seconds, writer.signal_at = None, 10, 100
    writer.zone = media.recording_zone("UTC")
    writer.stop, writer.aborted = clock, Event()
    writer._run()

    assert writer.exit_code == 0, writer.failure
    assert selected == [("sub", 0), ("main", switched_at)]
    assert len(parts) == 2
    assert parts[0].start == 95
    assert parts[0].end == pytest.approx(parts[1].start)
    assert parts[1].start == (102 if case == "main_reconnected" else 100)
    audio = [sample.at for sample in parts[0].samples if not sample.video]
    assert audio == [95 + tick / 10 for tick in range(50)] + ([99.98] if case == "resumed" else [])


@pytest.mark.parametrize("audio_wait_expired", [False, True])
def test_main_generation_change_during_handoff_puts_unneeded_tail_back_in_sub(monkeypatch, audio_wait_expired):
    pool = media.PacketBudget()
    sub = media.Feed(pool, 1, "sub", "tcp", "sub", 5)
    main = media.Feed(pool, 1, "main", "tcp", "main", 0)
    sub.streams = {0: SimpleNamespace(type="video"), 1: SimpleNamespace(type="audio")}
    spec = [
        (1.00, 0.80, True, True),
        (1.30, 0.90, True, False),   # dependency for the following pre-cut video
        (1.10, 1.00, True, False),
        (1.50, 1.10, True, False),   # unrelated late video, before one early AAC
        (1.14, 1.14, False, False),
        (1.70, 1.20, True, False),
        (1.16, 1.16, False, False),
    ]
    if audio_wait_expired:
        spec.pop()  # The last AAC packet never reaches the watermark.
    for number, (at, dts, video, key) in enumerate(spec, 1):
        pool.append(sub, media.Sample(number, SimpleNamespace(size=300), at, 0.02, video, key, dts))
    pool.append(main, media.Sample(1, SimpleNamespace(size=300), 1.15, 0.02, True, True, 1.15))
    muxed = []

    class Part:
        def __init__(self, _pattern, _role, sample, _templates, _zone):
            self.start = self.end = sample.at

        def write(self, sample):
            muxed.append(sample.number)
            self.end = max(self.end, sample.at + sample.span)
            if sample.number == 5:
                main.pool.clear(main)
                main.serial += 1

        def close(self):
            pass

    monkeypatch.setattr(media, "Part", Part)
    monkeypatch.setattr(media.time, "monotonic", lambda: 1.0)
    writer = media.BufferedWriter.__new__(media.BufferedWriter)
    writer.inputs = SimpleNamespace(second=main, select_analysis=lambda _: None)
    writer.part, writer.aborted, writer.written_end = None, Event(), 0.0
    writer.pattern, writer.segment_seconds, writer.zone = None, 10, media.recording_zone("UTC")
    writer._bind(sub, sub.next_key(1.0))
    assert writer._handoff_to_main(main.next_key(1.15), audio_wait_expired=audio_wait_expired) == "invalid"
    assert writer.feed is sub
    writer._pump(math.inf)
    assert sorted(muxed) == list(range(1, len(spec) + 1))
    assert [number for number in muxed if spec[number - 1][2]] == [1, 2, 3, 4, 6]


@pytest.mark.parametrize("sub_audio_stops", [False, True], ids=["complete-aac", "stalled-aac"])
def test_h264_reordered_handoff_keeps_decodable_pre_cut_video_and_audio(tmp_path, sub_audio_stops):
    import av

    def source(name, size, b_frames, audio_length=4):
        path = tmp_path / f"{name}.nut"
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error",
             "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=10",
             "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate=48000:duration={audio_length}",
             "-t", "4", "-c:v", "libx264", "-threads:v", "1",
             "-g", "20", "-sc_threshold", "0", "-bf", str(b_frames), "-b_strategy", "0",
             "-c:a", "aac", "-f", "nut", str(path)],
            capture_output=True, timeout=30,
        )
        assert result.returncode == 0, result.stderr.decode(errors="replace")
        return path

    def fill(feed, container, start):
        feed.streams = {stream.index: stream for stream in container.streams}
        first = None
        data = []
        for packet in container.demux():
            if packet.size <= 0 or packet.pts is None or not packet.time_base:
                continue
            video = packet.stream.type == "video"
            key = video and packet.is_keyframe
            pts = float(packet.pts * packet.time_base)
            if first is None:
                if not key:
                    continue
                first = pts
            dts = float(packet.dts * packet.time_base) if packet.dts is not None else None
            sample = media.Sample(
                len(data) + 1, packet, start + pts - first,
                float((packet.duration or 0) * packet.time_base) or (0.10 if video else 0.0),
                video, key, start + min(pts, dts) - first if dts is not None else None,
            )
            feed.pool.append(feed, sample)
            data.append(sample)
        return data

    def decoded_times(path, kind):
        with av.open(str(path)) as container:
            frames = list(container.decode(**{kind: 0}))
        assert frames
        origin = frames[0].pts * frames[0].time_base
        return [float(frame.pts * frame.time_base - origin) for frame in frames]

    def audio_packets(path):
        with av.open(str(path)) as container:
            return [(sha256(bytes(packet)).hexdigest(), packet.pts, packet.dts, packet.duration, packet.time_base)
                    for packet in container.demux(audio=0) if packet.size]

    sub_path, main_path = source("sub", "160x90", 3, 2.6 if sub_audio_stops else 4), source("main", "320x180", 0)
    source_start, sub_start, anchor = 100.0, 102.0, 103.15
    pool = media.PacketBudget()
    sub = media.Feed(pool, 1, "sub", "tcp", "sub", 5)
    main = media.Feed(pool, 1, "main", "tcp", "main", 0)
    with av.open(str(sub_path)) as sub_source, av.open(str(main_path)) as main_source:
        sub_samples = fill(sub, sub_source, source_start)
        main_samples = fill(main, main_source, anchor)
        # Live warmed Sub starts at a retained GOP. Use its second key so NUT
        # has already recovered DTS for the initial video reorder delay.
        sub_key = sub.next_key(sub_start)
        assert sub_key[1].at == pytest.approx(sub_start)
        first_past = next(i for i, sample in enumerate(sub_samples) if sample.at >= anchor)
        assert any(sample.video and sample.at < anchor for sample in sub_samples[first_past + 1:])

        def begin(pattern):
            writer = media.BufferedWriter.__new__(media.BufferedWriter)
            writer.inputs = SimpleNamespace(second=main, select_analysis=lambda _: None)
            writer.part, writer.aborted, writer.written_end = None, Event(), 0.0
            writer.pattern, writer.segment_seconds = tmp_path / pattern, 10
            writer.zone = media.recording_zone("UTC")
            writer._bind(sub, sub_key)
            return writer

        writer = begin("balanced-%Y.mp4")
        key = main.next_key(anchor)
        if sub_audio_stops:
            assert not any(not sample.video and sample.at >= anchor for sample in sub_samples)
            # Keep the test's live-Sub evidence distinct from the old source-stalled path.
            sub.last_progress = media.time.monotonic()
            assert writer._handoff_to_main(key) == "waiting_tail"
            assert writer._handoff_to_main(key, audio_wait_expired=True) == "switched"
        else:
            assert writer._handoff_to_main(key) == "switched"
        writer._pump(math.inf)
        writer._close_part()
        if sub_audio_stops:
            # The established whole-Sub-stalled path produces the same media
            # from this fixed tail. Check actual mux timestamps against it;
            # fragmented MP4 can shift output tracks from their NUT timebase.
            sub.last_progress = media.time.monotonic() - 3
            reference = begin("whole-sub-stalled-%Y.mp4")
            assert reference._handoff_to_main(key) == "switched"
            reference._close_part()

    sub_video, main_video = (list(tmp_path.glob(f"balanced-ev4-{role}-*.mp4")) for role in ("sub", "main"))
    assert len(sub_video) == len(main_video) == 1
    decoded_sub = decoded_times(sub_video[0], "video")
    expected_sub = [
        sample.at - sub_start for sample in sub_samples if sample.video and sub_start <= sample.at < anchor
    ]
    assert {round(t, 3) for t in expected_sub}.issubset({round(t, 3) for t in decoded_sub})
    # At most the short B-frame reordering tail may cross the Main anchor.
    assert anchor - sub_start - 0.10 <= max(decoded_sub) < anchor - sub_start + 0.40
    assert decoded_times(main_video[0], "video") == pytest.approx(
        [sample.at - anchor for sample in main_samples if sample.video], abs=.002,
    )
    decoded_audio = max(decoded_times(sub_video[0], "audio"))
    if sub_audio_stops:
        saved_aac = [sha256(bytes(sample.packet)).hexdigest() for sample in sub_samples
                     if not sample.video and sample.number > sub_key[1].number and sub_start <= sample.at < anchor]
        actual = audio_packets(sub_video[0])
        assert [digest for digest, *_ in actual] == saved_aac
        assert actual == audio_packets(next(tmp_path.glob("whole-sub-stalled-ev4-sub-*.mp4")))
        assert decoded_audio < anchor - sub_start - .2
    else:
        assert decoded_audio >= anchor - sub_start - 0.07
    assert max(decoded_times(main_video[0], "audio")) >= 3.8
