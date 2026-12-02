// Chronology coordinates represent real instants. A calendar label with no
// offset is accepted only as manual input for the server to resolve.
const OFFSET_SUFFIX = /T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/i;
const formats = new Map();

export function chronologyInstant(value) {
  if (value instanceof Date) return new Date(value.getTime());
  return new Date(typeof value === "string" && OFFSET_SUFFIX.test(value) ? value : NaN);
}

export function chronologyTimestampParam(value) {
  const instant = chronologyInstant(value);
  return Number.isFinite(instant.getTime()) ? instant.toISOString() : "";
}

export function chronologyPlayableBoundary(value) {
  const instant = chronologyInstant(value);
  // Browser seeks have millisecond precision. A precise file start must not
  // become a request just before that file because Date truncated microseconds.
  const fraction = typeof value === "string" && value.match(/\.(\d{4,})(?=Z|[+-]\d{2}:\d{2}$)/i)?.[1];
  if (fraction && /[1-9]/.test(fraction.slice(3))) instant.setTime(instant.getTime() + 1);
  return instant;
}

function formatter(timeZone) {
  const zone = timeZone || "UTC";
  if (!formats.has(zone)) {
    const options = { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" };
    let format;
    try { format = new Intl.DateTimeFormat("en-CA", options); }
    catch (_) { format = new Intl.DateTimeFormat("en-CA", { ...options, timeZone: "UTC" }); }
    if (formats.size >= 16) formats.delete(formats.keys().next().value);
    formats.set(zone, format);
  }
  return formats.get(zone);
}

export function chronologyClockFields(value, timeZone = "UTC") {
  const instant = chronologyInstant(value);
  if (!Number.isFinite(instant.getTime())) return null;
  const fields = Object.fromEntries(formatter(timeZone).formatToParts(instant).map(part => [part.type, part.value]));
  return { date: `${fields.year.padStart(4, "0")}-${fields.month}-${fields.day}`,
    time: `${fields.hour}:${fields.minute}:${fields.second}` };
}

export function compactChronologyDate(date) {
  return /^\d{4}-\d{2}-\d{2}$/.test(date) ? `${date.slice(8)}.${date.slice(5, 7)}.${date.slice(2, 4)}` : "";
}

export function parseCompactChronologyDate(input, calendarDate) {
  const value = input.trim();
  const local = /^(\d{1,2})\.(\d{1,2})\.(\d{2}|\d{4})$/.exec(value);
  // A short year stays in the century of the full date held by the calendar.
  const canonical = local
    ? `${local[3].length === 2 ? (calendarDate.slice(0, 2) || "20") + local[3] : local[3]}-${local[2].padStart(2, "0")}-${local[1].padStart(2, "0")}`
    : value;
  if (!/^\d{4}-\d{2}-\d{2}$/.test(canonical) || canonical.startsWith("0000")) return "";
  const check = new Date(`${canonical}T00:00:00Z`);
  return Number.isFinite(check.getTime()) && check.toISOString().slice(0, 10) === canonical ? canonical : "";
}

export function chronologyInputValue(value, timeZone) {
  const text = String(value || "");
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2})?$/.test(text)) return text;
  const fields = chronologyClockFields(value, timeZone);
  return fields ? `${fields.date}T${fields.time}` : "";
}

export function chronologyOffsetAt(ms, timeZone) {
  if (timeZone === "UTC") return 0;
  const fields = chronologyClockFields(new Date(ms), timeZone);
  return fields ? Date.parse(`${fields.date}T${fields.time}Z`) - Math.floor(ms / 1000) * 1000 : 0;
}

export function chronologyRangeMilliseconds(range) {
  // Both fields are instants. The explicit-offset display value is a safe
  // fallback for an older response; a naive display label is never accepted.
  return [chronologyPlayableBoundary(range?.start ?? range?.start_system).getTime(),
    chronologyPlayableBoundary(range?.end ?? range?.end_system).getTime()];
}
