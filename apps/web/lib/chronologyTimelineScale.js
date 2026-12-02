import { chronologyOffsetAt } from "./chronologyTime.js";

// One scale contract for the ruler, range requests and zoom controls.
export const TIMELINE_ZOOM_OPTIONS = [
  { key: "3h", label: "3ч", hours: 3, majorEveryMinutes: 15, minorEveryMinutes: 5 },
  { key: "6h", label: "6ч", hours: 6, majorEveryMinutes: 30, minorEveryMinutes: 15 },
  { key: "12h", label: "12ч", hours: 12, majorEveryMinutes: 60, minorEveryMinutes: 30 },
  { key: "24h", label: "24ч", hours: 24, majorEveryMinutes: 60, minorEveryMinutes: 30 },
  { key: "3d", label: "3д", hours: 72, majorEveryMinutes: 360, minorEveryMinutes: 180 },
  { key: "7d", label: "7д", hours: 168, majorEveryMinutes: 720, minorEveryMinutes: 360 },
];

export const TIMELINE_ZOOM_KEYS = TIMELINE_ZOOM_OPTIONS.map(option => option.key);
const SHORT_ZOOM_OPTIONS = [
  { key: "5m", label: "5 мин", hours: 5 / 60, majorEveryMinutes: 1, minorEveryMinutes: .5 },
  { key: "15m", label: "15 мин", hours: 15 / 60, majorEveryMinutes: 5, minorEveryMinutes: 1 },
  { key: "1h", label: "1 ч", hours: 1, majorEveryMinutes: 10, minorEveryMinutes: 5 },
];
const ALL_ZOOM_OPTIONS = [...SHORT_ZOOM_OPTIONS, ...TIMELINE_ZOOM_OPTIONS];
export const FULLSCREEN_TIMELINE_ZOOM_KEYS = [...SHORT_ZOOM_OPTIONS.map(option => option.key), "3h", "24h"];
export const TIMELINE_ZOOM_HOURS = Object.fromEntries(ALL_ZOOM_OPTIONS.map(option => [option.key, option.hours]));

export function timelineScale(key) {
  return ALL_ZOOM_OPTIONS.find(option => option.key === key) || TIMELINE_ZOOM_OPTIONS[3];
}

export function archivePreviewWindow(selection) {
  if (!selection || !(selection.end > selection.start)) return null;
  const { start, end } = selection;
  const needed = (end - start) * 1.18;
  const scale = ALL_ZOOM_OPTIONS.find(option => option.hours * 3600000 >= needed) || ALL_ZOOM_OPTIONS.at(-1);
  const centerMs = start + (end - start) / 2;
  const half = scale.hours * 1800000;
  return { ...selection, centerMs, zoomKey: scale.key, fromMs: centerMs - half, toMs: centerMs + half };
}

export function buildTimelineTickLabel(dt, zoomKey) {
  const pad = value => String(value).padStart(2, "0");
  const dateLabel = `${pad(dt.getUTCDate())}.${pad(dt.getUTCMonth() + 1)}`;
  const timeLabel = `${pad(dt.getUTCHours())}:${pad(dt.getUTCMinutes())}`;
  if (timelineScale(zoomKey).hours <= 24) return { primary: timeLabel, secondary: "", multiline: false };
  if (timeLabel === "00:00") return { primary: dateLabel, secondary: "", multiline: false };
  return { primary: dateLabel, secondary: timeLabel, multiline: true };
}

export function timelineAxis(centerMs, scale, timeZone = "UTC") {
  const spanMs = scale.hours * 3600000;
  const startMs = centerMs - spanMs / 2;
  const endMs = centerMs + spanMs / 2;
  const majorStepMs = scale.majorEveryMinutes * 60000;
  const minorStepMs = scale.minorEveryMinutes * 60000;
  const axisMarks = [];
  // Align to local clock ticks (including 30/45-minute offsets), but position
  // by elapsed UTC. Generate candidates for each offset in the visible
  // window, then keep only those valid at that instant. Both folds survive;
  // there is no phantom hour at a spring gap.
  const offsets = new Set([chronologyOffsetAt(startMs, timeZone), chronologyOffsetAt(endMs, timeZone)]);
  if (timeZone !== "UTC") {
    for (let probe = startMs + 21600000; probe < endMs; probe += 21600000) {
      offsets.add(chronologyOffsetAt(probe, timeZone));
    }
  }
  for (const offset of offsets) {
    const first = Math.ceil((startMs + offset) / minorStepMs) * minorStepMs - offset;
    for (let ms = first; ms <= endMs; ms += minorStepMs) {
      if (offsets.size > 1 && chronologyOffsetAt(ms, timeZone) !== offset) continue;
      const isMajor = (ms + offset) % majorStepMs === 0;
      axisMarks.push({ ms, isMajor, tickLabel: isMajor ? buildTimelineTickLabel(new Date(ms + offset), scale.key) : null,
        leftPct: (ms - startMs) / spanMs * 100 });
    }
  }
  if (offsets.size > 1) axisMarks.sort((a, b) => a.ms - b.ms);
  return { startMs, endMs, axisMarks };
}

// Minimum painted widths must not seek a short recording into an adjacent gap.
export function recordingRangeTarget(startMs, endMs, ratio) {
  return startMs + Math.max(0, Math.min(1, ratio)) * Math.max(0, endMs - startMs - 1);
}
