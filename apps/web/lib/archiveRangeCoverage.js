import { chronologyInstant, chronologyRangeMilliseconds } from "./chronologyTime.js";

function instantMicros(value) {
  const milliseconds = chronologyInstant(value).getTime();
  const fraction = typeof value === "string" ? value.match(/\.(\d+)(?:Z|[+-]\d{2}:\d{2})$/i)?.[1] : null;
  return milliseconds * 1000 + Number(fraction?.padEnd(6, "0").slice(3, 6) || 0);
}

export function mergeTimelineRangeResponses(earlier, extension) {
  const observedEarlier = chronologyInstant(earlier.observed_at).getTime();
  const observedExtension = chronologyInstant(extension.observed_at).getTime();
  const items = {};
  for (const [id, next] of Object.entries(extension.items || {})) {
    const before = earlier.items?.[id];
    const ranges = [...(before?.ranges || []), ...(next.ranges || [])]
      .map(range => ({ range, bounds: [instantMicros(range.start ?? range.start_system),
        instantMicros(range.end ?? range.end_system)] }))
      .sort((a, b) => a.bounds[0] - b.bounds[0] || a.bounds[1] - b.bounds[1]);
    const merged = [];
    for (const item of ranges) {
      const last = merged.at(-1);
      if (last && item.bounds[0] <= last.bounds[1] + 2_000_000) {
        if (item.bounds[1] > last.bounds[1]) {
          last.bounds[1] = item.bounds[1];
          last.range = { ...last.range, end: item.range.end, end_system: item.range.end_system };
        }
      } else merged.push(item);
    }
    items[id] = { ...next, ranges: merged.map(item => item.range),
      coverage_complete: before?.coverage_complete === true && next.coverage_complete === true };
  }
  return { ...extension, items, observed_at: Number.isFinite(observedExtension) && observedExtension < observedEarlier
    ? extension.observed_at : earlier.observed_at };
}

const COVERAGE_TTL_MS = 60_000;
const LIVE_EDGE_MS = 10 * 60_000;
export const ARCHIVE_LOOKAHEAD_MS = 4500;

export function archiveRangeCoverage(response, window, nowMs = Date.now()) {
  const observed = chronologyInstant(response?.observed_at ?? response?.observed_at_system).getTime();
  if (!Number.isFinite(observed)) return null;
  const items = {};
  for (const [id, item] of Object.entries(response?.items || {})) {
    if (item.coverage_complete !== true || !Array.isArray(item.ranges)) continue;
    const ranges = item.ranges.map(chronologyRangeMilliseconds);
    if (!ranges.every(([start, end]) => Number.isFinite(start) && Number.isFinite(end) && end > start)) continue;
    const merged = [];
    for (const interval of ranges.sort((a, b) => a[0] - b[0] || a[1] - b[1])) {
      const last = merged.at(-1);
      if (last && interval[0] <= last[1]) last[1] = Math.max(last[1], interval[1]);
      else merged.push(interval);
    }
    items[id] = merged;
  }
  return { from: window.fromMs, to: Math.min(window.toMs, observed - LIVE_EDGE_MS), at: nowMs, items };
}

export function knownArchiveGap(coverage, cameraId, targetMs, nowMs = Date.now()) {
  const ranges = coverage?.items[String(cameraId)];
  if (!ranges || nowMs < coverage.at || nowMs - coverage.at >= COVERAGE_TTL_MS
      || targetMs < coverage.from || targetMs >= coverage.to) return null;
  // A gap exists only if no confirmed UTC interval covers the target.
  let low = 0, high = ranges.length;
  while (low < high) {
    const middle = (low + high) >>> 1;
    if (ranges[middle][1] <= targetMs) low = middle + 1;
    else high = middle;
  }
  const interval = ranges[low];
  if (interval && interval[0] <= targetMs) return null;
  return { next: interval && interval[0] < coverage.to ? interval[0] : null };
}

export function limitEmptyArchiveAdvance(coverage, cameraIds, previousMs, nextMs, nowMs = Date.now()) {
  let result = nextMs;
  for (const id of cameraIds) {
    const boundary = knownArchiveGap(coverage, id, previousMs, nowMs)?.next;
    if (boundary != null && boundary < result) result = boundary;
  }
  return result;
}

export function archiveLookupBackoff(previous, nowMs = Date.now()) {
  const failures = previous?.lookupState === "error" ? Math.min((previous.lookupFailures || 1) + 1, 5) : 1;
  return { lookupFailures: failures, retryAfterMs: nowMs + Math.min(30_000, 2000 * 2 ** (failures - 1)) };
}
