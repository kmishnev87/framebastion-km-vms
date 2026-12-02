import assert from "node:assert/strict";
import { test } from "node:test";
import { archiveEndManual, archiveEndWallText, archiveEndWindows, availableArchiveEndDays, nearestArchiveEnd } from "../lib/archiveExportEnd.js";

const real = value => Date.parse(value);
const wall = value => real(`${value}Z`);
const day = 86400000;

test("the cutoff is inclusive to the second; later typed times and dates clamp", () => {
  const start = real("2026-12-03T14:05:12Z");
  const max = start + day;
  const slots = archiveEndWindows(start, max, "Asia/Yekaterinburg");
  const toInstant = value => real(`${value}+05:00`);
  assert.deepEqual(availableArchiveEndDays(slots), ["2026-12-03", "2026-12-04"]);
  const select = value => nearestArchiveEnd(slots, wall(value), wall(value), wall(value));
  assert.equal(select("2026-12-03T19:05:12"), null);
  assert.equal(select("2026-12-03T19:05:13").instant, start + 1000);
  assert.equal(select("2026-12-04T19:05:12").instant, max);
  assert.equal(select("2026-12-04T19:05:13"), null);
  for (const text of ["04.12.26 19:18", "2026-12-05T00:00:00", "04.12.2026 19:05:13"])
    assert.deepEqual(archiveEndManual(text, "2026-12-03", slots, max, toInstant), { state: "clamped", instant: max });
  assert.deepEqual(archiveEndManual("04.12.2026 19:05:12", "2026-12-03", slots, max, toInstant), { state: "selected", instant: max });
  assert.deepEqual(archiveEndManual("03.12.2026 19:05:12", "2026-12-03", slots, max, toInstant), { state: "tooEarly" });
  assert.deepEqual(archiveEndManual("31.11.2026 16:00", "2026-12-03", slots, max, toInstant), { state: "invalid" });
  assert.equal(archiveEndWallText("2026-12-04T19:05:12"), "04.12.2026 19:05:12");
});

test("spring forward uses real hours, rejects missing time and can reach a third calendar date", () => {
  const start = real("2026-03-08T04:30:00Z");
  const slots = archiveEndWindows(start, start + day, "America/New_York");
  assert.deepEqual(availableArchiveEndDays(slots), ["2026-03-07", "2026-03-08", "2026-03-09"]);
  const skipped = wall("2026-03-08T02:30:00");
  const last = wall("2026-03-09T00:30:00");
  assert.equal(nearestArchiveEnd(slots, skipped, skipped, skipped), null);
  assert.deepEqual(nearestArchiveEnd(slots, last, last, last), { wall: last, instant: start + day });
});

test("fall back can accept the later occurrence when the earlier one precedes the start", () => {
  const start = real("2026-11-01T05:50:00Z");
  const max = start + day;
  const slots = archiveEndWindows(start, max, "America/New_York");
  const fixed = wall("2026-11-01T01:15:00");
  assert.deepEqual(nearestArchiveEnd(slots, fixed, fixed, fixed), { wall: fixed, instant: real("2026-11-01T06:15:00Z") });
  assert.deepEqual(archiveEndManual("01.11.2026 01:15:00", "2026-11-01", slots, max, () => real("2026-11-01T05:15:00Z")),
    { state: "selected", instant: real("2026-11-01T06:15:00Z") });
});

test("no selectable days without a valid start; month rollover uses the two real dates", () => {
  assert.deepEqual(archiveEndWindows(NaN, NaN, "UTC"), []);
  const start = real("2026-12-31T23:59:58Z");
  assert.deepEqual(availableArchiveEndDays(archiveEndWindows(start, start + day, "UTC")),
    ["2026-12-31", "2027-01-01"]);
});
