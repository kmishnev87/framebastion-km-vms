import { chronologyOffsetAt } from "./chronologyTime.js";
import { nearestPickerChoice, parsePickerField, pickerFieldText } from "./productDateTimePicker.js";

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

export const nearestArchiveEnd = nearestPickerChoice;
export const archiveEndWallText = local => pickerFieldText(local, "datetime");

export function archiveEndManual(text, calendarDate, windows, max, toInstant) {
  const local = parsePickerField(text, "datetime", calendarDate);
  if (local === "") return { state: "empty" };
  if (!local) return { state: "invalid" };
  const wall = Date.parse(`${local}Z`);
  const choice = nearestArchiveEnd(windows, wall, wall, wall);
  if (choice) return { state: "selected", instant: choice.instant };
  const instant = toInstant(local);
  if (Number.isFinite(instant) && instant > max) return { state: "clamped", instant: max };
  if (Number.isFinite(instant)) return { state: "tooEarly" };
  if (windows.length && wall > Math.max(...windows.map(window => window.last))) return { state: "clamped", instant: max };
  return { state: "invalid" };
}
