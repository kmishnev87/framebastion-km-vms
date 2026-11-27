import { chronologyRangeMilliseconds } from "./chronologyTime.js";

// This padding affects rendering only, never the selected time or data requests.
export function timelineRenderWindow(centerMs, spanMs) {
  const padding = Math.min(60_000, spanMs / 32);
  const anchor = Math.floor(centerMs / padding) * padding;
  const base = anchor - spanMs / 2;
  const shiftPct = -(centerMs - anchor) / spanMs * 100;
  return { base, paddedEnd: base + spanMs + padding, center: anchor + padding / 2, padding, shiftPct };
}

export function timeBound(rows, target, time, after = false) {
  let lo = 0, hi = rows.length;
  while (lo < hi) {
    const mid = (lo + hi) >>> 1;
    const value = time(rows[mid]);
    if (value < target || after && value === target) lo = mid + 1;
    else hi = mid;
  }
  return lo;
}

export function indexTimelineRanges(cameras, parseRange = chronologyRangeMilliseconds) {
  return new Map(Object.entries(cameras || {}).map(([camera, payload]) => {
    const entries = (Array.isArray(payload?.ranges) ? payload.ranges : []).flatMap((range, index) => {
      const [start, end] = parseRange(range);
      return Number.isFinite(start) && Number.isFinite(end) && end > start ? [{ range, start, end, index }] : [];
    }).sort((a, b) => a.start - b.start || a.index - b.index);
    let end = Number.NEGATIVE_INFINITY;
    const ends = entries.map((item) => (end = Math.max(end, item.end)));
    return [camera, { entries, ends }];
  }));
}

export function timelineRangeBounds(data, start, end) {
  if (!data) return [0, 0];
  return [timeBound(data.ends, start, value => value, true),
    timeBound(data.entries, end, item => item.start)];
}

export function timelineRangesBetween(data, start, end) {
  const [first, last] = timelineRangeBounds(data, start, end);
  return first < last ? data.entries.slice(first, last).filter(item => item.end > start) : [];
}

export function timelineLabelCandidates(majorMarks, axisWidth, spanMs, first, end, minimumGap = 56) {
  if (!(axisWidth > 0 && spanMs > 0) || first >= end) return new Set();
  const step = majorMarks.length > 1 ? majorMarks[1].ms - majorMarks[0].ms : 1;
  const spacing = majorMarks.length > 1 ? step / spanMs * axisWidth : axisWidth;
  const stride = Math.max(1, Math.ceil(minimumGap / Math.max(1, spacing)));
  return new Set(majorMarks.slice(first, end).filter(mark => Math.round(mark.ms / step) % stride === 0)
    .map(mark => mark.ms));
}
