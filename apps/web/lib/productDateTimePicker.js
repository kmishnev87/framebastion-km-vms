import { parseCompactChronologyDate } from "./chronologyTime.js";

export const PICKER_SECOND = 1000;
export const PICKER_MINUTE = 60 * PICKER_SECOND;
export const PICKER_HOUR = 60 * PICKER_MINUTE;
export const PICKER_DAY = 24 * PICKER_HOUR;
export const padPickerNumber = value => String(value).padStart(2, "0");
export const pickerWall = ms => new Date(ms).toISOString().slice(0, 19);
export const pickerDay = ms => Date.parse(pickerWall(ms).slice(0, 10) + "T00:00:00Z");
const CLOCK_DATE = "2000-01-03";

export function pickerFieldText(value, mode, shortYear = false) {
  if (mode === "time") return value || "";
  const [day, time] = (value || "").split("T");
  if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) return "";
  const text = day.slice(8) + "." + day.slice(5, 7) + "." + day.slice(shortYear ? 2 : 0, 4);
  return mode === "date" ? text : time ? text + " " + (time.length === 5 ? time + ":00" : time) : "";
}

export function parsePickerField(raw, mode, contextDate, seconds = mode === "datetime") {
  const text = raw.trim();
  if (!text) return "";
  if (mode === "date") return parseCompactChronologyDate(text, contextDate) || null;
  const split = mode === "datetime"
    ? /^(\d{4}-\d{2}-\d{2}|\d{1,2}\.\d{1,2}\.(?:\d{2}|\d{4}))[T ](\d{1,2}:\d{2}(?::\d{2})?)$/i.exec(text)
    : ["", "", text];
  if (!split) return null;
  const [hour, minute, second = "00"] = (/^\d{1,2}:\d{2}(?::\d{2})?$/.test(split[2]) ? split[2].split(":") : []);
  if (hour == null || hour > 23 || minute > 59 || second > 59 || (!seconds && split[2].split(":").length !== 2)) return null;
  const clock = hour.padStart(2, "0") + ":" + minute + (seconds ? ":" + second : "");
  if (mode === "time") return clock;
  const day = parseCompactChronologyDate(split[1], contextDate);
  return day ? day + "T" + clock : null;
}

export function pickerValueWall(value, mode) {
  if (!value) return NaN;
  if (mode === "time") return Date.parse(CLOCK_DATE + "T" + value + "Z");
  return Date.parse(value + (mode === "date" ? "T00:00:00Z" : "Z"));
}

export function pickerValueAt(wall, mode, seconds) {
  const local = pickerWall(wall);
  if (mode === "date") return local.slice(0, 10);
  if (mode === "time") return local.slice(11, seconds ? 19 : 16);
  return local;
}

// Several windows can represent a daylight-saving gap or repeated hours.
export function nearestPickerChoice(windows, first, last, preferred) {
  if (!windows) {
    const wall = Math.max(first, Math.min(last, preferred));
    return { wall, instant: wall };
  }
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

export function movePickerMonth(month, delta) {
  if (!/^\d{4}-\d{2}$/.test(month) || month < "0001-01" || month > "9999-12") return null;
  const next = new Date(month + "-01T00:00:00Z");
  next.setUTCMonth(next.getUTCMonth() + delta);
  const iso = next.toISOString().slice(0, 7);
  return /^\d{4}-\d{2}$/.test(iso) && iso >= "0001-01" ? iso : null;
}

export function pickerMonthCells(month) {
  const first = new Date(month + "-01T00:00:00Z");
  const last = new Date(first);
  last.setUTCMonth(first.getUTCMonth() + 1, 0);
  const offset = (first.getUTCDay() + 6) % 7;
  return Array.from({ length: 42 }, (_, i) => {
    const day = i - offset + 1;
    return day > 0 && day <= last.getUTCDate() ? month + "-" + padPickerNumber(day) : null;
  });
}

export function pickerOffset(anchor, bounds, menu, aboveMinY) {
  const first = bounds.top + 8, last = Math.max(first, bounds.bottom - menu.height - 8);
  const below = anchor.bottom + 4, above = anchor.top - menu.height - 4;
  const fits = top => top >= first && top <= last;
  const placement = fits(below) ? "below" : fits(above) && (aboveMinY == null || above >= aboveMinY) ? "above" : "detached";
  const left = placement === "detached" ? (bounds.left + bounds.right - menu.width) / 2 : anchor.left;
  return {
    left: Math.max(bounds.left + 8, Math.min(left, bounds.right - menu.width - 8)),
    top: placement === "below" ? below : placement === "above" ? above : (first + last) / 2,
    placement,
  };
}
