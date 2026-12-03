import { test } from "node:test";
import assert from "node:assert/strict";
import { movePickerMonth, nearestPickerChoice, parsePickerField, pickerFieldText, pickerMonthCells,
  pickerOffset, pickerValueAt, pickerValueWall } from "../lib/productDateTimePicker.js";
import { storageCameraPage } from "../lib/storageCameraPages.js";

test("the three picker modes preserve precision and reject rollover", () => {
  assert.equal(parsePickerField("2.12.26", "date", "2026-12-03"), "2026-12-02");
  assert.equal(parsePickerField("31.11.2026", "date", "2026-12-03"), null);
  assert.equal(parsePickerField("3.12.26 9:58:01", "datetime", "2026-12-03"), "2026-12-03T09:58:01");
  assert.equal(parsePickerField("2026-12-03T24:00:00", "datetime", "2026-12-03"), null);
  assert.equal(parsePickerField("23:55", "time", ""), "23:55");
  assert.equal(parsePickerField("23:55:01", "time", ""), null);
  assert.equal(pickerValueAt(pickerValueWall("00:05", "time"), "time", false), "00:05");
  assert.equal(pickerFieldText("2026-12-03T09:58:01", "datetime", true), "03.12.26 09:58:01");
});

test("calendar columns start on Monday and month navigation is stable", () => {
  const feb = pickerMonthCells("2028-02");
  assert.equal(feb.length, 42);
  assert.deepEqual(feb.slice(0, 3), [null, "2028-02-01", "2028-02-02"]);
  assert.equal(feb.filter(Boolean).at(-1), "2028-02-29");
  assert.equal(movePickerMonth("2026-12", 1), "2027-01");
  assert.equal(movePickerMonth("0001-01", -1), null);
  assert.equal(movePickerMonth("9999-12", 1), null);
  assert.equal(nearestPickerChoice([{ first: 12, last: 25, offset: 3 }], 8, 24, 10).instant, 9);
});

test("a popup above a low toolbar stays inside a narrow viewport", () => {
  const bounds = { left: 0, top: 0, right: 390, bottom: 560 };
  assert.deepEqual(pickerOffset({ left: 335, top: 500, bottom: 534 }, bounds, { width: 296, height: 372 }),
    { left: 86, top: 124, placement: "above" });
  assert.deepEqual(pickerOffset({ left: 0, top: 80, bottom: 110 }, bounds, { width: 200, height: 150 }),
    { left: 8, top: 114, placement: "below" });
});

test("placement uses the visual viewport rather than overlapping the field when both sides are short", () => {
  const anchor = { left: 335, top: 220, bottom: 254 };
  const bounds = { left: 40, top: 30, right: 410, bottom: 460 };
  assert.deepEqual(pickerOffset(anchor, bounds, { width: 270, height: 340 }),
    { left: 90, top: 75, placement: "detached" });
  assert.deepEqual(pickerOffset(anchor, bounds, { width: 270, height: 180 }),
    { left: 132, top: 258, placement: "below" });
  const narrowClip = { left: 34, top: 619, bottom: 657 }, menu = { width: 276, height: 344 };
  const phone = { left: 0, top: 0, right: 390, bottom: 844 };
  assert.equal(pickerOffset(narrowClip, phone, menu).placement,"above");
  assert.equal(pickerOffset(narrowClip, phone, menu, 500).placement,"detached");
});

test("storage pagination includes exactly sixteen rows and clamps the last page", () => {
  const list = Array.from({ length: 49 }, (_, i) => i + 1);
  assert.equal(storageCameraPage(list.slice(0, 16), 1).count, 1);
  assert.deepEqual(storageCameraPage(list, 2).items, list.slice(16, 32));
  assert.deepEqual(storageCameraPage(list, 4).items, [49]);
  assert.equal(storageCameraPage(list.slice(0, 17), 4).page, 2);
  assert.deepEqual(storageCameraPage([], 4), { page: 1, count: 1, items: [], numbers: [1], first: 0, last: 0 });
});
