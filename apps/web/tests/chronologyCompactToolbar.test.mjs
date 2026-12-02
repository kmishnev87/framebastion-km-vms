import assert from "node:assert/strict";
import test from "node:test";
import { chronologyClockFields, compactChronologyDate, parseCompactChronologyDate } from "../lib/chronologyTime.js";

test("the visible date gets shorter without changing the product clock or the search date", () => {
  const { date, time } = chronologyClockFields("2026-12-01T22:04:05Z", "Asia/Yekaterinburg");
  assert.equal(compactChronologyDate(date), "02.12.26");
  assert.equal(time, "03:04:05");
  assert.equal(parseCompactChronologyDate("02.12.26", date), date);
  assert.equal(parseCompactChronologyDate("2.12.2026", date), date);
  assert.equal(parseCompactChronologyDate("2026-12-02", date), date);
  assert.equal(parseCompactChronologyDate("29.2.00", "2000-12-02"), "2000-02-29");
  assert.equal(parseCompactChronologyDate("31.12.99", "1999-12-02"), "1999-12-31");
});

test("invalid or unfinished dates do not turn into a different search day", () => {
  for (const date of ["", "02.12.2", "31.11.26", "29.02.26", "12.00.26", "2026-12-32", "0000-01-01"])
    assert.equal(parseCompactChronologyDate(date, "2026-12-02"), "");
});
