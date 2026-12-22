"""Bounded compressed-packet history. No archive I/O while waiting for an event."""
from __future__ import annotations

import logging
import math
import os
import subprocess
import threading
import time
import traceback
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, replace
import io
from pathlib import Path

from recorder_core.capture_clock import CaptureClock
from recorder_core.live_relay import RecorderRelay
from recorder_core.media_process import local_media_inputs, media_command
from recorder_core.segment_time import part_name, recording_zone
from recorder_core.still_source import AFTER_SECONDS, MATCH_SECONDS, MAX_CLIP, PRIORITY_FEED, Window, register

PACKET_OVERHEAD = 512  # Account for Python/AVPacket objects as well as payload.
MAX_CAMERA_BYTES = 64 * 1024 * 1024
MAX_TOTAL_BYTES = 192 * 1024 * 1024
SWITCH_GUARD_SECONDS = 1.0
HANDOFF_TAIL_PACKETS = 512
HANDOFF_TAIL_WAIT_SECONDS = 3.0
MAX_MEDIA_SILENCE = 20.0
INITIAL_CLOCK_WINDOW = 8.0
INITIAL_CLOCK_SHIFT = 1.2
RETRY_SECONDS = (5, 15, 30, 60, 120)
_clock_log = logging.getLogger("kmvms.recorder.capture_clock")


@dataclass(frozen=True, slots=True)
class Sample:
    number: int
    packet: object
    at: float
    span: float
    video: bool
    key: bool
    decode_at: float | None = None
    clock_revision: int = 0

    @property
    def size(self):
        return self.packet.size + PACKET_OVERHEAD


@dataclass(frozen=True, slots=True)
class HandoffTail:
    through: int
    video_through: int
    before: float


class Gop:
    def __init__(self, feed, sample):
        self.feed = feed
        self.samples = [sample]
        self.size = sample.size
        self.video_end = sample.at + sample.span


class PacketBudget:
    """One shared ledger; time/byte pressure removes whole, oldest GOPs."""

    def __init__(self, per_camera=MAX_CAMERA_BYTES, total=MAX_TOTAL_BYTES):
        self.lock = threading.RLock()
        self.per_camera = per_camera
        self.limit = total
        self.total = 0
        self.cameras = {}
        self.groups = OrderedDict()

    def _remove(self, group, pressure=False):
        del self.groups[group]
        feed = group.feed
        assert feed.groups.popleft() is group
        if group is feed.current:
            feed.current = None  # Never continue a GOP missing its keyframe.
        self.total -= group.size
        remaining = self.cameras[feed.camera_id] - group.size
        if remaining:
            self.cameras[feed.camera_id] = remaining
        else:
            del self.cameras[feed.camera_id]
        if pressure:
            feed.limited_until = time.monotonic() + feed.keep

    def clear(self, feed):
        with self.lock:
            while feed.groups:
                self._remove(feed.groups[0])

    def append(self, feed, sample):
        with self.lock:
            if sample.video:
                # Retain complete GOPs; an older GOP that straddles the cutoff
                # may still be useful to an already active writer.
                while (len(feed.groups) > 1
                       and feed.groups[1].samples[0].at <= sample.at - feed.keep):
                    self._remove(feed.groups[0])
                if feed.groups and sample.at - feed.groups[0].samples[0].at > feed.keep + 8:
                    self._remove(feed.groups[0], pressure=True)
            elif feed.current is None:
                return
            if sample.size > min(self.limit, self.per_camera):
                if feed.current and not sample.key:
                    while feed.groups:
                        self._remove(feed.groups[0], pressure=True)
                feed.current = None
                feed.limited_until = time.monotonic() + feed.keep
                return
            while self.cameras.get(feed.camera_id, 0) + sample.size > self.per_camera:
                old = next(group for group in self.groups if group.feed.camera_id == feed.camera_id)
                self._remove(old, pressure=True)
            while self.total + sample.size > self.limit:
                self._remove(next(iter(self.groups)), pressure=True)
            if sample.key:
                group = feed.current = Gop(feed, sample)
                feed.groups.append(group)
                self.groups[group] = None
            elif feed.current is not None:
                feed.current.samples.append(sample)
                feed.current.size += sample.size
                if sample.video:
                    feed.current.video_end = max(feed.current.video_end, sample.at + sample.span)
            else:
                return
            self.total += sample.size
            self.cameras[feed.camera_id] = self.cameras.get(feed.camera_id, 0) + sample.size


def capture_command(url, transport):
    return ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-max_alloc", "16777216",
            "-rtsp_transport", transport, "-timeout", "10000000", "-analyzeduration", "800000",
            "-probesize", "262144", "-i", url, "-map", "0:v:0", "-map", "0:a:0?",
            "-c:v", "copy", "-c:a", "aac", "-f", "nut", "-write_index", "0", "-flush_packets", "1", "pipe:1"]


class Feed:
    """One subprocess receives a logical RTSP profile; its pipe stays private."""

    def __init__(self, pool, camera_id, url, transport, role, seconds, command=capture_command, *, tap=None, still=False):
        self.pool, self.camera_id, self.url, self.transport, self.role = pool, camera_id, url, transport, role
        self.command = command
        self.tap = tap
        self.still = still
        self.still_guard = threading.Lock()
        self.still_ready = False
        self.unregister_still = lambda: None
        self.keep = max(8, seconds + 6)  # Also allow the poll-to-writer handoff and live consumption.
        self.groups = deque()
        self.current = None
        self.streams = {}
        self.serial = 0
        self.sequence = 0
        self.latest_at = None
        self.limited_until = 0.0
        self.last_progress = self.started = self.retry_at = 0.0
        self.retry = 0
        self.proc = self.thread = None

    def ensure(self):
        now = time.monotonic()
        if self.proc is not None:
            if (self.proc.poll() is None and self.thread.is_alive()
                    and now - max(self.started, self.last_progress) < MAX_MEDIA_SILENCE):
                return
            self.close()
            self.retry_at = now + RETRY_SECONDS[min(self.retry, len(RETRY_SECONDS) - 1)]
            self.retry += 1
        if not self.url or now < self.retry_at:
            return
        self.serial += 1
        self.started, self.last_progress = now, 0.0
        relay = None
        try:
            command = self.command(self.url, self.transport)
            if self.command is capture_command:
                relay = RecorderRelay.open(os.getenv("AI_EVENT_ROOT"), self.camera_id, self.role,
                                          self.url, self.transport)
            argv, env = media_command(relay.args(command) if relay else command, read_paths=local_media_inputs(command))
            self.proc = subprocess.Popen(argv, env=env, close_fds=True, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, bufsize=0, **(relay.popen_options() if relay else {}))
        except OSError:
            self.retry_at = now + RETRY_SECONDS[min(self.retry, len(RETRY_SECONDS) - 1)]
            self.retry += 1
            return
        finally:
            if relay:
                relay.done_spawning()
        self.thread = threading.Thread(target=self._read, args=(self.proc, self.serial), daemon=True)
        self.thread.start()
        with self.still_guard:
            self.still_ready = True
            if self.still:
                self._register_still()

    def _register_still(self):
        self.unregister_still = register(os.getenv("AI_EVENT_ROOT"), self.camera_id, self.role,
                                         self.url, self.transport, PRIORITY_FEED, self.still_window)

    def set_still(self, enabled):
        with self.still_guard:
            if self.still == enabled:
                return
            self.still = enabled
            if enabled and self.still_ready:
                self._register_still()
            elif not enabled:
                self.unregister_still()
                self.unregister_still = lambda: None

    def _settle_initial_clock(self, shift, revision):
        # Called under the packet ledger lock. Initial demux buffering can
        # offset the first few seconds without removing any media. Relabel
        # only that still-retained startup history, never a completed file.
        for group in self.groups:
            group.samples[:] = [replace(sample, at=sample.at + shift,
                decode_at=None if sample.decode_at is None else sample.decode_at + shift,
                clock_revision=revision) for sample in group.samples]
            group.video_end += shift
        if self.latest_at is not None:
            self.latest_at += shift

    def _read(self, proc, serial):
        try:
            import av

            with av.open(proc.stdout, format="nut", buffer_size=4096,
                         options={"probesize": "32768", "analyzeduration": "100000"}) as source:
                streams = {s.index: s for s in source.streams if s.type in {"video", "audio"}}
                clock = None
                prior_video_dts = None
                last_clock_log = float("-inf")
                for packet in source.demux(tuple(streams.values())):
                    if packet.size <= 0 or packet.pts is None or not packet.time_base:
                        continue
                    video = packet.stream.type == "video"
                    key = video and packet.is_keyframe
                    pts = float(packet.pts * packet.time_base)
                    dts = float((packet.dts if packet.dts is not None else packet.pts) * packet.time_base)
                    now = time.monotonic()
                    if video and prior_video_dts is not None and (dts < prior_video_dts or dts - prior_video_dts > 4):
                        # Timestamp reset or a hole: finish the old part and re-anchor the next GOP.
                        with self.pool.lock:
                            if self.serial != serial:
                                return
                            self.pool.clear(self)
                            self.serial += 1
                            serial = self.serial
                            self.latest_at = None
                        clock = None
                    if video:
                        prior_video_dts = dts
                    if clock is None:
                        if not key:
                            continue
                        clock = CaptureClock()
                        clock_began = now
                    settle_shift = None
                    if video:
                        previous_clock = clock.revision
                        previous_offset = clock.offset if clock.arrival_offset is not None else None
                        previous_calendar = clock.calendar_offset
                        clock.observe(pts, now, time.time(), boundary=key)
                        if clock.revision != previous_clock:
                            shift = clock.offset - previous_offset
                            if (clock.revision == 1 and now - clock_began <= INITIAL_CLOCK_WINDOW
                                    and abs(shift) <= INITIAL_CLOCK_SHIFT and clock.calendar_offset == previous_calendar):
                                settle_shift = shift
                            if abs(shift) >= 1 and now - last_clock_log >= 60:
                                last_clock_log = now
                                _clock_log.warning("frame_clock_adjusted camera=%s role=%s shift_ms=%d",
                                                   self.camera_id, self.role, round(shift * 1000))
                    at = pts + clock.offset
                    # Keep the decode clock on the same axis as presentation.
                    # A missing DTS is not proof that the next frame cannot
                    # have an earlier PTS.
                    decode_at = min(pts, dts) + clock.offset if packet.dts is not None else None
                    span = float((packet.duration or 0) * packet.time_base)
                    if video and not span:
                        rate = streams[packet.stream.index].average_rate
                        span = float(1 / rate) if rate and 0 < rate <= 240 else 0.04
                    with self.pool.lock:
                        if self.serial != serial:
                            return
                        if settle_shift is not None:
                            self._settle_initial_clock(settle_shift, clock.revision)
                        if video:
                            self.last_progress = now
                            if now - self.started > 30:
                                self.retry = 0
                            self.latest_at = max(self.latest_at or at, at + span)
                        self.streams = streams
                        self.sequence += 1
                        self.pool.append(self, Sample(self.sequence, packet, at, span, video, key, decode_at,
                                                      clock.revision))
                    if key and self.tap is not None:
                        try:
                            # Outside the archive packet-ledger lock. Analysis
                            # must never break capture or exert backpressure.
                            self.tap(self, serial, packet)
                        except Exception:
                            pass
        except Exception:
            # RTSP input details and credentials must not escape this thread.
            return

    def close(self):
        with self.still_guard:
            self.still_ready = False
            self.unregister_still()
            self.unregister_still = lambda: None
        with self.pool.lock:
            self.serial += 1
            self.pool.clear(self)
            self.latest_at = None
            self.streams = {}
            self.limited_until = 0.0
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=2)
            self.thread.join(timeout=1)
            if not self.thread.is_alive():
                self.proc.stdout.close()
            self.proc = self.thread = None

    def still_window(self, at, *, after=False, trace=None):
        """Copy references under the packet lock; mux a short video-only prefix outside it."""
        trace = {} if trace is None else trace
        with self.pool.lock:
            if not self.groups:
                return None
            groups = tuple(self.groups)
            trace["first_ms"] = round((groups[0].samples[0].at - at) * 1000)
            trace["last_ms"] = round((max(sample.at for sample in groups[-1].samples if sample.video) - at) * 1000)
            target = at
            first = min(group.samples[0].at for group in groups)
            if at < first:
                if not after or first - at > AFTER_SECONDS:
                    return None
                target = first
            start = next((index for index in range(len(groups) - 1, -1, -1)
                          if groups[index].samples[0].at <= target < groups[index].video_end), None)
            if start is None:
                # The event can fall in a real packet gap just before a keyframe.
                # Keep the original target (no second allowance after the gap)
                # and never bridge a reset of the camera's time mapping.
                start = next((i for i in range(1, len(groups))
                              if groups[i - 1].video_end <= target < groups[i].samples[0].at
                              and groups[i].samples[0].at <= target + MATCH_SECONDS
                              and groups[i - 1].samples[0].clock_revision == groups[i].samples[0].clock_revision), None)
            if start is None or target - groups[start].samples[0].at > 8:
                return None
            # Include decode-order lookahead so a B-frame near the target is
            # not lost; this does not retain extra packets in the capture path.
            horizon = target + MATCH_SECONDS + .5
            if (start + 1 < len(groups) and groups[start + 1].samples[0].at <= horizon
                    and groups[start].samples[0].clock_revision == groups[start + 1].samples[0].clock_revision):
                selected = (groups[start], groups[start + 1])
            else:
                selected = (groups[start],)
            packets = []
            matched = False
            tail = None
            bytes_total = 0
            for group in selected:
                for sample in group.samples:
                    if not sample.video:
                        continue
                    if sample.decode_at is not None and sample.decode_at > horizon:
                        break
                    bytes_total += sample.packet.size
                    if bytes_total > MAX_CLIP - 65536 or len(packets) >= 1024:
                        return None
                    # Use presentation time, not DTS or the nominal duration
                    # of the preceding frame. Keep the decode-order prefix intact.
                    if target <= sample.at <= target + MATCH_SECONDS:
                        matched = True
                    tail = sample.number
                    packets.append(sample.packet)
            if not matched or not packets:
                return None
            trace["tail"] = tail
            start_at = selected[0].samples[0].at
            template = self.streams.get(packets[0].stream.index)
        if template is None:
            return None
        import av

        data = io.BytesIO()
        time_base = packets[0].time_base
        original = packets[0].pts * time_base
        presentation = [round((packet.pts * packet.time_base - original) / time_base) for packet in packets]
        # A decoder may not know DTS for the first reordered frames. Using
        # their PTS as DTS can place them after a later packet in decode order.
        # Repair the mux's decode clock backwards, without moving any PTS.
        decode = [0] * len(packets)
        following = None
        for i in range(len(packets) - 1, -1, -1):
            packet = packets[i]
            stamp = presentation[i] if packet.dts is None else round((packet.dts * packet.time_base - original) / time_base)
            decode[i] = min(stamp, presentation[i]) if following is None else min(stamp, presentation[i], following - 1)
            following = decode[i]
        with av.open(data, "w", format="matroska", options={"avoid_negative_ts": "disabled"}) as clip:
            output = clip.add_stream_from_template(template, opaque=True)
            for i, packet in enumerate(packets):
                copy = av.Packet(bytes(packet))
                copy.stream, copy.time_base = output, time_base
                copy.pts, copy.dts = presentation[i], decode[i]
                copy.duration = round((packet.duration or 0) * packet.time_base / time_base)
                copy.is_keyframe = packet.is_keyframe
                clip.mux(copy)
        lower = target - start_at
        return Window("matroska", lower, lower + MATCH_SECONDS, data.getvalue())

    def next_key(self, at, after=0):
        with self.pool.lock:
            for group in self.groups:
                sample = group.samples[0]
                if sample.number > after and sample.at >= at:
                    return self.serial, sample, dict(self.streams)
        return None

    def next_samples(self, serial, cursor, limit=64):
        with self.pool.lock:
            if serial != self.serial:
                return ()
            result = []
            for group in self.groups:
                if group.samples[-1].number <= cursor:
                    continue
                index = max(0, cursor + 1 - group.samples[0].number)
                result.extend(group.samples[index:index + limit - len(result)])
                if len(result) == limit:
                    break
            return result

    def handoff_tail(self, serial, cursor, before, *, input_stalled=False, audio_wait_expired=False):
        """Plan the shortest video decode prefix and audio before the presentation cut."""
        with self.pool.lock:
            if self.serial != serial:
                return None
            samples = self.next_samples(serial, cursor, limit=HANDOFF_TAIL_PACKETS)
            audio_past_cut = not any(stream.type == "audio" for stream in self.streams.values())

        video_past_cut = False
        through = video_through = cursor
        for sample in samples:
            if sample.at < before:
                through = sample.number
                if sample.video:
                    video_through = sample.number
            if sample.video:
                # In the NUT packet stream, DTS advances in decode order
                # and cannot exceed PTS. A future PTS alone is not a horizon.
                if sample.decode_at is not None and sample.decode_at >= before:
                    video_past_cut = True
            elif sample.at >= before:
                # The single AAC track is not reordered.
                audio_past_cut = True
            if video_past_cut and audio_past_cut:
                return HandoffTail(through, video_through, before)

        # Once audio has had its grace period, require the same video decode
        # watermark, but drain all retained pre-cut audio even if it follows
        # that watermark in the queue. A bounded scan is not exhaustion.
        # Preserve the existing fallback for an entirely stalled Sub.
        if len(samples) < HANDOFF_TAIL_PACKETS and (input_stalled or (video_past_cut and audio_wait_expired)):
            return HandoffTail(through, video_through, before)
        return None

    def status(self, seconds):
        now = time.monotonic()
        with self.pool.lock:
            if not self.url:
                phase = "not_configured"
            elif not self.proc or self.proc.poll() is not None or not self.thread.is_alive() or self.retry_at > now:
                phase = "unavailable"
            elif not self.groups or now - self.last_progress > 4:
                phase = "waiting_keyframe"
            else:
                phase = "ready"
            available = 0
            if phase == "ready" and self.latest_at is not None:
                start = next((group.samples[0].at for group in self.groups
                              if group.samples[0].at >= self.latest_at - seconds), self.latest_at)
                available = max(0, math.floor(self.latest_at - start))
            return phase, available, now < self.limited_until


class Part:
    def __init__(self, pattern, role, first, templates, zone):
        import av

        self.start = first.at
        self.end = first.at
        source = first.packet
        self.origin = source.pts * source.time_base
        self.role = role
        target = part_name(pattern, role, self.start, zone)
        # Fragmented MP4 and short MKV clusters keep persisted packets recoverable
        # using the existing interrupted-segment path after power loss.
        options = ({"movflags": "frag_keyframe+empty_moov+default_base_moof+global_sidx", "flush_packets": "1"}
                   if target.suffix == ".mp4" else {"cluster_time_limit": "1000", "flush_packets": "1"})
        options["max_interleave_delta"] = "500000"
        # A backwards adjustment of the calendar must never overwrite a file.
        self.output = target.open("xb", buffering=0)
        try:
            self.container = av.open(self.output, "w", format="mp4" if target.suffix == ".mp4" else "matroska",
                                     options=options)
            # We copy compressed packets. PyAV otherwise looks up an
            # encoder for video even though this part never encodes frames.
            self.streams = {
                index: self.container.add_stream_from_template(stream, opaque=True)
                for index, stream in templates.items()
            }
        except Exception:
            try:
                if hasattr(self, "container"):
                    self.container.close()
            finally:
                self.output.close()
            raise
        self.av = av

    def write(self, sample):
        raw = sample.packet
        if not sample.video and sample.at < self.start:
            return
        packet = self.av.Packet(bytes(raw))
        packet.stream = self.streams[raw.stream.index]
        packet.time_base = raw.time_base
        offset = round(self.origin / raw.time_base)
        packet.pts = raw.pts - offset
        packet.dts = (raw.dts if raw.dts is not None else raw.pts) - offset
        packet.duration = raw.duration or 0
        packet.is_keyframe = raw.is_keyframe
        self.container.mux(packet)
        if sample.video:
            self.end = max(self.end, self.start + float(raw.pts * raw.time_base - self.origin) + sample.span)

    def close(self):
        try:
            self.container.close()
        finally:
            self.output.close()


class BufferedWriter:
    """Process-shaped adapter for the existing start/stop/recovery state machine.

    Archive I/O is confined to this episode thread. Capture and its RAM history
    are independent and remain available for the next episode.
    """

    stderr = None

    def __init__(self, inputs, pattern, segment_seconds, signal_at, *, zone=None):
        self.inputs, self.pattern, self.segment_seconds = inputs, pattern, segment_seconds
        self.signal_at = signal_at
        self.zone = zone or recording_zone()
        self.pid = None  # No independent archive-writing FFmpeg process.
        self.exit_code = None
        self.failure = None
        self.write_errno = None
        self.stop = threading.Event()
        self.aborted = threading.Event()
        self.part = None
        self.part_clock_revision = 0
        self.feed = None
        self.serial = self.cursor = 0
        self.written_end = inputs.written_end
        self.stream_role = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def poll(self):
        return self.exit_code

    def terminate(self):
        self.stop.set()

    def kill(self):
        self.aborted.set()
        self.stop.set()

    def wait(self, timeout=None):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise subprocess.TimeoutExpired("buffered archive writer", timeout)
        return self.exit_code

    def _close_part(self):
        if self.part:
            part, self.part = self.part, None
            part.close()

    def _bind(self, feed, key):
        self._close_part()
        self.feed, self.serial, self.cursor, self.templates = feed, key[0], key[1].number - 1, key[2]
        self.stream_role = feed.role
        self.inputs.select_analysis(feed)

    def _write_sample(self, sample):
        if sample.key and (self.part is None or self.part_clock_revision != sample.clock_revision
                           or sample.at - self.part.start >= self.segment_seconds):
            self._close_part()
            self.part = Part(self.pattern, self.feed.role, sample, self.templates, self.zone)
            self.part_clock_revision = sample.clock_revision
        if self.part is not None:
            self.part.write(sample)
            self.written_end = max(self.written_end, self.part.end)

    def _pump(self, before, max_batches=8, *, tail=None, withheld=None):
        # Re-open only on a valid keyframe after an evicted/missing packet.
        through = tail.through if tail else None
        for _ in range(max_batches):
            samples = self.feed.next_samples(self.serial, self.cursor)
            if not samples:
                return (self.feed.serial == self.serial and not self.aborted.is_set()
                        and (through is None or self.cursor >= through))
            for sample in samples:
                if self.aborted.is_set():
                    return False
                if through is not None and sample.number > through:
                    return self.cursor >= through
                if sample.at >= before:
                    return True
                if sample.number != self.cursor + 1:
                    self._close_part()
                self.cursor = sample.number
                if tail and (sample.number > tail.video_through if sample.video else sample.at >= tail.before):
                    withheld.append(sample)
                else:
                    self._write_sample(sample)
                if self.cursor == through:
                    return True
        # A slice ending on the batch budget says nothing about the remaining feed.
        return False

    def _handoff_to_main(self, key, *, audio_wait_expired=False):
        anchor = key[1]
        if not self._pump(anchor.at):
            return "draining"
        tail = self.feed.handoff_tail(
            self.serial, self.cursor, anchor.at, input_stalled=time.monotonic() - self.feed.last_progress > 2,
            audio_wait_expired=audio_wait_expired,
        )
        if tail is None:
            return "waiting_tail"
        # Keep earlier video references even if they are shown just after
        # the anchor, but no unrelated late video while draining early AAC.
        # Hold only the unwanted suffix of each track within the bounded
        # tail; it is still needed if the Main key disappears before bind.
        withheld = []
        if tail.through > self.cursor and not self._pump(math.inf, tail=tail, withheld=withheld):
            if not self.aborted.is_set():
                for sample in withheld:
                    self._write_sample(sample)
            return "draining"
        # The main feed may have advanced or restarted while we muxed Sub.
        # Bind only to the same retained keyframe, never to an obsolete generation.
        main = self.inputs.second
        retained = main.next_key(anchor.at, after=anchor.number - 1)
        if retained is None or retained[0] != key[0] or retained[1].number != anchor.number:
            for sample in withheld:
                self._write_sample(sample)
            return "invalid"
        self._bind(main, retained)
        return "switched"

    def _run(self):
        inp = self.inputs
        cutover = None
        tail_wait_started = None
        audio_wait_deadline = None
        rejected_anchor = None
        try:
            first_at = max(self.written_end - .001, self.signal_at - inp.seconds)
            while not self.stop.is_set():
                if not inp.warm:
                    inp.primary.ensure()
                if inp.second:
                    inp.second.ensure()
                if self.feed and self.feed.serial != self.serial:
                    self._close_part()
                    self.feed = None
                    cutover = None
                    audio_wait_deadline = None
                    self.stream_role = None
                    inp.select_analysis(inp.primary)
                if not self.feed:
                    # MAIN is allowed even if the optional prehistory input is absent.
                    # This isn't a silent quality substitution; missing Sub is reported.
                    primary_key = inp.primary.next_key(max(first_at, self.written_end - .001))
                    if primary_key:
                        self._bind(inp.primary, primary_key)
                    elif inp.second:
                        main_key = inp.second.next_key(max(self.signal_at, self.written_end - .001))
                        if main_key:
                            self._bind(inp.second, main_key)
                if self.feed:
                    pending = inp.second and self.feed is inp.primary
                    limit = time.time() - SWITCH_GUARD_SECONDS if pending else math.inf
                    if pending:
                        if cutover is not None:
                            anchor = cutover[1]
                            retained = inp.second.next_key(anchor.at, after=anchor.number - 1)
                            if retained is None or retained[0] != cutover[0] or retained[1].number != anchor.number:
                                cutover = None
                        if cutover is None:
                            after = rejected_anchor[1] if rejected_anchor and rejected_anchor[0] == inp.second.serial else 0
                            key = inp.second.next_key(max(self.written_end - .001, self.signal_at), after=after)
                            if key and (inp.primary.latest_at is None or inp.primary.latest_at >= key[1].at - .08
                                        or time.monotonic() - inp.primary.last_progress > 2):
                                cutover = key
                                tail_wait_started = None
                    if cutover is not None:
                        # Across bounded batches Sub owns everything before the chosen
                        # keyframe, even if Main was already ready at our first tick.
                        now = time.monotonic()
                        state = self._handoff_to_main(cutover, audio_wait_expired=(
                            audio_wait_deadline is not None and now >= audio_wait_deadline
                        ))
                        if state == "switched":
                            cutover = None
                            audio_wait_deadline = None
                            self._pump(math.inf)
                        elif state == "invalid":
                            cutover = None
                        elif state == "waiting_tail":
                            # Audio gets one grace period for this continuous
                            # Sub generation, not a fresh one at every Main key.
                            if audio_wait_deadline is None:
                                audio_wait_deadline = now + HANDOFF_TAIL_WAIT_SECONDS
                            if tail_wait_started is None:
                                tail_wait_started = now
                            elif now - tail_wait_started >= HANDOFF_TAIL_WAIT_SECONDS:
                                # Keep writing Sub instead of stalling live
                                # recording or repeatedly selecting this key.
                                rejected_anchor = (cutover[0], cutover[1].number)
                                cutover = None
                                self._pump(limit)
                    else:
                        self._pump(limit)
                self.stop.wait(.1)
            if self.feed and not self.aborted.is_set():
                # Drain the fixed tail already received at stop. The caller
                # still owns the shutdown deadline and may abort the writer.
                end = time.time()
                while self.feed.serial == self.serial and not self.aborted.is_set():
                    if self._pump(end):
                        break
            self._close_part()
            self.exit_code = 0
        except Exception as exc:
            # Code location is useful for diagnosing mux errors without
            # publishing source credentials or archive paths from the exception.
            leaf = traceback.extract_tb(exc.__traceback__)[-1]
            self.write_errno = getattr(exc, "errno", None)
            self.failure = f"buffered_writer_failed:{type(exc).__name__}:{leaf.name}:{leaf.lineno}"
            try:
                self._close_part()
            finally:
                self.exit_code = 1
        finally:
            inp.written_end = max(inp.written_end, self.written_end)


class BufferedCamera:
    def __init__(self, pool, camera_id, recording_url, recording_role, preview_url, preview_role, transport, profile, seconds,
                 command=capture_command, *, analysis=None, analysis_switch=None, still=False):
        self.seconds = seconds
        self.warm = profile != "economical"
        self.written_end = 0.0
        self.analysis = analysis
        self.analysis_switch = analysis_switch
        self.analysis_id = uuid.uuid4().hex[:12] if analysis else ""
        self.analysis_epoch = 0
        self.analysis_lock = threading.Lock() if analysis else None
        two_inputs = profile == "balanced" and recording_url != preview_url
        self.primary = Feed(pool, camera_id, preview_url if two_inputs else recording_url, transport,
                            preview_role if two_inputs else recording_role, seconds, command, tap=self._tap if analysis else None, still=still)
        self.second = Feed(pool, camera_id, recording_url, transport, recording_role, 0, command,
                           tap=self._tap if analysis else None, still=still) if two_inputs else None
        self.analysis_input = self.primary

    def set_still(self, enabled):
        self.primary.set_still(enabled)
        if self.second is not None:
            self.second.set_still(enabled)

    def _stream_token(self, serial):
        return f"{self.analysis_id}:{self.analysis_epoch}:{serial}"

    def select_analysis(self, feed):
        if self.analysis_lock is None:
            return
        with self.analysis_lock:
            if self.analysis_input is feed:
                return
            self.analysis_input = feed
            self.analysis_epoch += 1
            if self.analysis_switch is not None:
                try:
                    self.analysis_switch(self._stream_token(feed.serial))
                except Exception:
                    pass

    def _tap(self, feed, serial, packet):
        if self.analysis_lock.acquire(blocking=False):
            try:
                if feed is self.analysis_input and feed.serial == serial:
                    self.analysis(self._stream_token(serial), packet)
            finally:
                self.analysis_lock.release()

    def prime(self, writer=None):
        # For AI balanced, Sub is only the waiting/prehistory source and the
        # hands-off input while Main warms. Once real Main media is being
        # written, analysis follows it and the unneeded Sub socket is closed.
        if (self.analysis and self.second and writer and writer.feed is self.second and writer.part
                and writer.written_end > writer.part.start and time.monotonic() - self.second.last_progress < 4):
            if self.primary.proc:
                self.primary.close()
                self.primary.retry_at = 0
            return
        if self.warm:
            self.primary.ensure()

    def idle(self):
        self.select_analysis(self.primary)
        if not self.warm and self.primary.proc:
            self.primary.close()
            self.primary.retry = 0
            self.primary.retry_at = 0
        if self.second:
            if self.second.proc:
                self.second.close()
            self.second.retry = 0
            self.second.retry_at = 0

    def close(self):
        self.idle()
        self.primary.close()

    def status(self, writer=None):
        phase, available, limited = self.primary.status(self.seconds)
        if not self.warm and not writer:
            phase = "disabled_by_profile"
        main = self.second.status(0)[0] if self.second and writer else None
        return {"prebuffer_status": phase, "prebuffer_seconds_available": available,
                "prebuffer_capacity_limited": limited, "main_stream_status": main,
                "active_stream": writer.stream_role if writer else None}
