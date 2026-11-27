export const WEEK_DAYS = [1, 2, 3, 4, 5, 6, 7];
export const MAX_SCHEDULE_WINDOWS = 14;

export const emptySchedule = () => ({ windows: [], alerts: "always" });
export const newWindow = () => ({ days: [1, 2, 3, 4, 5], start: 8 * 60, end: 18 * 60 });
export const regularRecording = (mode) => mode === "continuous" || mode === "scheduled";

export function validWindow(window) {
  const { days, start, end } = window || {};
  return Array.isArray(days) && days.length > 0 && days.length <= 7
    && days.every(day => WEEK_DAYS.includes(day)) && new Set(days).size === days.length
    && [start, end].every(value => Number.isInteger(value) && value >= 0 && value <= 1439)
    && (start !== end || start === 0);
}

export function scheduleProblem(schedule) {
  if (!Array.isArray(schedule?.windows) || schedule.windows.length === 0) return "schedule_add_first";
  if (schedule.windows.length > MAX_SCHEDULE_WINDOWS || !schedule.windows.every(validWindow)) return "schedule_time_invalid";
  return "";
}

export function normalizedSchedule(schedule, source) {
  return {
    windows: (schedule?.windows || []).map(w => ({ days: [...w.days].sort((a,b) => a-b), start: w.start, end: w.end })),
    alerts: source !== "none" && schedule?.alerts === "schedule" ? "schedule" : "always",
  };
}

export function weekBands(schedule) {
  const days = WEEK_DAYS.map(() => []);
  const add = (day, start, end) => { if (start < end) days[day].push([start, end]); };
  for (const range of schedule?.windows || []) {
    if (!validWindow(range)) continue;
    const { start, end } = range;
    for (const day of range.days) {
      if (start === end) add(day - 1, 0, 1440);
      else if (start < end) add(day - 1, start, end);
      else { add(day - 1, start, 1440); add(day % 7, 0, end); }
    }
  }
  return days.map(bands => {
    const merged = [];
    for (const [start, end] of bands.sort((a,b) => a[0]-b[0])) {
      const last = merged.at(-1);
      if (last && start <= last[1]) last[1] = Math.max(last[1], end);
      else merged.push([start, end]);
    }
    return merged;
  });
}

export const clockText = (minutes) => Number.isInteger(minutes)
  ? [Math.floor(minutes / 60), minutes % 60].map(n => String(n).padStart(2, "0")).join(":") : "";

export function clockMinutes(text) {
  if (!/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(text)) return null;
  const [hours, minutes] = text.split(":").map(Number);
  return hours * 60 + minutes;
}
