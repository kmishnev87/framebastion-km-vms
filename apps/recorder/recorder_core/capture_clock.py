"""Map media presentation time to NAS time without rewriting packet timestamps."""
from collections import deque
from math import isfinite


class CaptureClock:
    # Take the least delayed observation from each of three real-time windows.
    # Neither a single late packet nor a catch-up burst is a new clock reference.
    WINDOW = 1.0
    DRIFT = .4
    STABLE_SPREAD = .30
    CALENDAR_STEP = .75

    def __init__(self):
        self.samples = deque(maxlen=3)
        self.window = None
        self.latest_media = float("-inf")
        self.arrival_offset = None
        self.calendar_offset = None
        self.revision = 0

    @property
    def offset(self):
        return self.arrival_offset + self.calendar_offset

    def observe(self, media, monotonic, wall, *, boundary):
        """Observe an advancing video timestamp; publish changes only at a cut point."""
        if not (isfinite(media) and isfinite(monotonic) and isfinite(wall)):
            return
        receipt, calendar = monotonic - media, wall - monotonic
        if self.arrival_offset is None:
            self.arrival_offset, self.calendar_offset = receipt, calendar

        if media > self.latest_media:
            self.latest_media = media
            if self.window is None:
                self.window = monotonic, media, receipt
            else:
                start, first, best = self.window
                age = monotonic - start
                if age >= self.WINDOW:
                    # Check that it really was a window of live advancement,
                    # not a stalled socket or several seconds read in a burst.
                    flowing = age <= 1.7 and abs((media - first) - age) <= .34
                    if flowing:
                        self.samples.append(best)
                    else:
                        self.samples.clear()
                    self.window = monotonic, media, receipt
                else:
                    self.window = start, first, min(best, receipt)

        if not boundary:
            return
        old = self.offset
        if abs(calendar - self.calendar_offset) >= self.CALENDAR_STEP:
            # A correction of the NAS clock is not drift of the video clock.
            self.calendar_offset = calendar
        if len(self.samples) == self.samples.maxlen and monotonic - self.window[0] <= self.WINDOW:
            lower, upper = min(self.samples), max(self.samples)
            if upper - lower <= self.STABLE_SPREAD and lower - .25 <= receipt <= upper + .40:
                if abs(lower - self.arrival_offset) >= self.DRIFT:
                    self.arrival_offset = lower
        if self.offset != old:
            self.revision += 1
