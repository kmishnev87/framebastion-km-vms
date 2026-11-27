export function reconcilePlaybackMembership(tiles, previous = {}) {
  const retained = {};
  const missing = [];
  for (const tile of tiles) {
    const playback = previous[tile.id];
    if (playback && String(playback.sourceCameraId ?? playback.cameraId ?? "") === String(tile.cameraId)) retained[tile.id] = playback;
    else missing.push(tile);
  }
  return { retained, missing };
}

export function selectTimelineLabels(marks, width, minimumGap = 56) {
  const major = marks.filter((mark) => mark.isMajor && mark.tickLabel);
  if (!Number.isFinite(width) || width <= 0 || !major.length) return new Set();
  const spacing = major.length > 1 ? (major[1].leftPct - major[0].leftPct) * width / 100 : width;
  const stride = Math.max(1, Math.ceil(minimumGap / Math.max(1, spacing)));
  const step = major.length > 1 ? major[1].ms - major[0].ms : 1;
  const visible = major.filter((mark) => {
    const x = mark.leftPct * width / 100;
    return Math.round(mark.ms / step) % stride === 0 && x >= minimumGap / 2 && x <= width - minimumGap / 2;
  });
  return new Set(visible.map((mark) => mark.ms));
}

export function timelineRangeWindow(centerMs, spanMs) {
  const paddingMs = Math.min(spanMs / 8, 15 * 60 * 1000);
  return { fromMs: centerMs - spanMs / 2 - paddingMs, toMs: centerMs + spanMs / 2 + paddingMs };
}

export function timelineRangeWindowCovers(window, desired) {
  return Boolean(window && window.zoomKey === desired.zoomKey && window.cameraKey === desired.cameraKey
    && window.fromMs <= desired.fromMs && window.toMs >= desired.toMs);
}

export function timelineRangesNeedReload(loaded, desired, nowMs) {
  return !timelineRangeWindowCovers(loaded, desired) || !Number.isFinite(loaded.fetchedAt)
    || nowMs < loaded.fetchedAt || nowMs - loaded.fetchedAt >= 60_000;
}

export function timelineRangeFetchPlan(loaded, padded, nowMs) {
  const full = { request: padded, window: padded, previous: null };
  if (!loaded?.response || !loaded.complete || loaded.zoomKey !== padded.zoomKey
      || loaded.cameraKey !== padded.cameraKey || nowMs < loaded.fetchedAt || nowMs - loaded.fetchedAt >= 60_000) return full;
  const fromMs = Math.min(loaded.fromMs, padded.fromMs);
  const toMs = Math.max(loaded.toMs, padded.toMs);
  if (fromMs >= toMs || toMs - fromMs > 1.25 * (padded.toMs - padded.fromMs)) return full;
  if (padded.toMs > loaded.toMs && padded.fromMs >= loaded.fromMs && padded.fromMs < loaded.toMs) {
    return { request: { ...padded, fromMs: loaded.toMs }, window: { ...padded, fromMs, toMs }, previous: loaded };
  }
  if (padded.fromMs < loaded.fromMs && padded.toMs <= loaded.toMs && padded.toMs > loaded.fromMs) {
    return { request: { ...padded, toMs: loaded.fromMs }, window: { ...padded, fromMs, toMs }, previous: loaded };
  }
  return full;
}

export function timelineRangeRetry(previous, requested, nowMs) {
  const same = previous?.cameraKey === requested.cameraKey && previous.zoomKey === requested.zoomKey
    && previous.fromMs < requested.toMs && requested.fromMs < previous.toMs;
  const failures = same ? Math.min(5, previous.failures + 1) : 1;
  return { ...requested, failures, retryAt: nowMs + Math.min(30_000, 2_000 * 2 ** (failures - 1)) };
}
