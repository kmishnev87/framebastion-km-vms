import { chronologyOffsetAt, parseCompactChronologyDate } from "./chronologyTime.js";

const SECOND = 1000;
const DAY = 86400 * SECOND;
const PROBE = 1800 * SECOND;

// Project the real (start, max] interval to selectable wall-clock seconds.
// On a clock change this can contain a gap or two occurrences of the same time.
export function archiveEndWindows(start, max, zone) {
  const first = (Math.floor(start / SECOND) + 1) * SECOND;
  const last = Math.floor(max / SECOND) * SECOND;
  if (!Number.isFinite(first) || !Number.isFinite(last) || first > last) return [];
  const windows = [];
  let segment = first, offset = chronologyOffsetAt(first, zone), probe = first;
  while (probe < last) {
    const next = Math.min(last, probe + PROBE);
    const nextOffset = chronologyOffsetAt(next, zone);
    if (nextOffset !== offset) {
      let lo = probe / SECOND, hi = next / SECOND;
      while (hi - lo > 1) {
        const mid = Math.floor((lo + hi) / 2);
        if (chronologyOffsetAt(mid * SECOND, zone) === offset) lo = mid;
        else hi = mid;
      }
      const transition = hi * SECOND;
      windows.push({ first: segment + offset, last: transition - SECOND + offset, offset });
      segment = transition;
      offset = nextOffset;
    }
    probe = next;
  }
  windows.push({ first: segment + offset, last: last + offset, offset });
  return windows;
}

export function availableArchiveEndDays(windows) {
  const dates = new Set();
  for (const window of windows) {
    for (let day = Math.floor(window.first / DAY) * DAY; day <= window.last; day += DAY)
      dates.add(new Date(day).toISOString().slice(0, 10));
  }
  return [...dates].sort();
}

export function nearestArchiveEnd(windows, first, last, preferred) {
  let best = null, distance = Infinity;
  for (const window of windows) {
    const lo = Math.max(first, window.first), hi = Math.min(last, window.last);
    if (lo > hi) continue;
    const wall = Math.min(hi, Math.max(lo, preferred));
    const candidate = { wall, instant: wall - window.offset };
    const diff = Math.abs(wall - preferred);
    if (diff < distance || (diff === distance && candidate.instant < best?.instant)) {
      distance = diff;
      best = candidate;
    }
  }
  return best;
}

export function archiveEndWallText(local) {
  const match = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2})(?::(\d{2}))?$/.exec(local || "");
  return match ? `${match[3]}.${match[2]}.${match[1]} ${match[4]}:${match[5] || "00"}` : "";
}

export function archiveEndManual(text, calendarDate, windows, max, toInstant) {
  const raw = text.trim();
  if (!raw) return { state: "empty" };
  const parts = /^(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.(?:\d{2}|\d{4}))[T ](\d{1,2}):(\d{2})(?::(\d{2}))?$/i.exec(raw);
  if (!parts || Number(parts[2]) > 23 || Number(parts[3]) > 59 || Number(parts[4] || 0) > 59)
    return { state: "invalid" };
  const date = parseCompactChronologyDate(parts[1], calendarDate || "");
  if (!date) return { state: "invalid" };
  const local = `${date}T${parts[2].padStart(2, "0")}:${parts[3]}:${parts[4] || "00"}`;
  const wall = Date.parse(`${local}Z`);
  const choice = nearestArchiveEnd(windows, wall, wall, wall);
  if (choice) return { state: "selected", instant: choice.instant };
  const instant = toInstant(local);
  if (Number.isFinite(instant) && instant > max) return { state: "clamped", instant: max };
  if (Number.isFinite(instant)) return { state: "tooEarly" };
  if (windows.length && wall > Math.max(...windows.map(window => window.last))) return { state: "clamped", instant: max };
  return { state: "invalid" };
}
