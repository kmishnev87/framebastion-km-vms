import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";
import { FULLSCREEN_TIMELINE_ZOOM_KEYS, TIMELINE_ZOOM_KEYS, TIMELINE_ZOOM_HOURS, timelineScale, timelineAxis, recordingRangeTarget } from "../lib/chronologyTimelineScale.js";

const moduleFrom = async name => import(`data:text/javascript;base64,${Buffer.from(fs.readFileSync(new URL(`../lib/${name}.js`, import.meta.url), "utf8")).toString("base64")}`);
const { selectTimelineLabels } = await moduleFrom("workspaceContinuity");

test("six shared scales preserve 24h default and give range requests the exact visible span", () => {
  assert.deepEqual(TIMELINE_ZOOM_KEYS, ["3h", "6h", "12h", "24h", "3d", "7d"]);
  assert.equal(timelineScale("unknown").key, "24h");
  for (const key of TIMELINE_ZOOM_KEYS) {
    const { startMs, endMs } = timelineAxis(Date.UTC(2026, 10, 15, 0, 7), timelineScale(key));
    assert.equal(endMs - startMs, TIMELINE_ZOOM_HOURS[key] * 3600000);
    assert.equal((startMs + endMs) / 2, Date.UTC(2026, 10, 15, 0, 7));
  }
});

test("single-camera fullscreen can seek in five- and fifteen-minute windows without changing regular scales", () => {
  assert.deepEqual(FULLSCREEN_TIMELINE_ZOOM_KEYS, ["5m", "15m", "1h", "3h", "24h"]);
  const center = Date.UTC(2026, 10, 15, 0, 2);
  for (const [key, minutes] of [["5m",5],["15m",15],["1h",60]]) {
    const { startMs, endMs, axisMarks } = timelineAxis(center, timelineScale(key));
    assert.equal(endMs - startMs, minutes * 60000);
    assert.equal((startMs + endMs) / 2, center);
    assert.ok(axisMarks.length > 3);
    assert.ok(axisMarks.some(tick => tick.isMajor && /^\d{2}:\d{2}$/.test(tick.tickLabel.primary)));
  }
});

test("12h/6h/3h use hour/half-hour/quarter-hour labels, with aligned minor ticks across midnight", () => {
  for (const [key, major, minor] of [["12h", 60, 30], ["6h", 30, 15], ["3h", 15, 5]]) {
    const scale = timelineScale(key);
    const axis = timelineAxis(Date.UTC(2026, 10, 15, 0, 7), scale);
    assert.equal(scale.majorEveryMinutes, major);
    assert.equal(scale.minorEveryMinutes, minor);
    for (const tick of axis.axisMarks) {
      assert.ok(tick.ms >= axis.startMs && tick.ms <= axis.endMs);
      assert.equal(tick.ms % (minor * 60000), 0);
      if (tick.isMajor) {
        assert.match(tick.tickLabel.primary, /^\d{2}:\d{2}$/);
        assert.equal(tick.tickLabel.multiline, false);
        assert.equal(tick.ms % (major * 60000), 0);
      } else assert.equal(tick.tickLabel, null);
    }
    for (const width of [180, 390, 800, 1400]) {
      const labels = selectTimelineLabels(axis.axisMarks, width);
      const x = axis.axisMarks.filter(t => labels.has(t.ms)).map(t => t.leftPct * width / 100);
      assert.ok(x.length > 0);
      x.slice(1).forEach((value, i) => assert.ok(value - x[i] >= 56 - 1e-6));
    }
  }
});

test("painted minimum-width subsecond/short recording never seeks into an adjacent gap", () => {
  for (const duration of [300, 1505, 60_000]) for (const ratio of [-1, 0, .5, 1, 2]) {
    const start = Date.UTC(2026, 10, 14, 21, 11, 9);
    const target = recordingRangeTarget(start, start + duration, ratio);
    assert.ok(target >= start && target < start + duration);
  }
});

for (const section of ["live", "chronology"]) test(`${section}: Add all requests the grid, preserves existing tiles and does not add deleted archive cameras`, async () => {
  const { workspaceAdditions, layoutWorkspaceGrid } = await import("../lib/workspaceEqualGrid.js");
  const source = fs.readFileSync(new URL(`../app/${section}/page.js`, import.meta.url), "utf8");
  const fn = source.slice(source.indexOf("  function addAllCameras()"), source.indexOf("  function handleDrop("));
  const existing = { id: "existing", cameraId: "1", stream: "main", muted: false };
  const retained = { id: "retained", cameraId: "9" };
  let tiles = [existing, retained], grid = false;
  const ctx = { tiles, orderedCameras: [{ id: 1 }, { id: 2 }, ...(section === "chronology" ? [{ id: 3, deleted: true }] : [])],
    workspaceLayout: {add(candidates, options) {
      grid = options.all;
      tiles = layoutWorkspaceGrid([...tiles, ...workspaceAdditions(tiles,candidates).tiles], {width:1920,height:1080});
    } }, normalizeTile: t => t, nextZIndex: () => 3,
    DEFAULT_W_PCT: .5, DEFAULT_H_PCT: .5, defaultStream: () => "sub" };
  vm.runInNewContext(fn + ";addAllCameras();", ctx);
  assert.equal(grid, true);
  assert.deepEqual(Array.from(tiles, t => t.cameraId), ["1", "9", "2"]);
  assert.equal(tiles[0].id, existing.id);
  assert.equal(tiles[0].stream, existing.stream);
  assert.equal(tiles[0].muted, existing.muted);
  assert.equal(tiles[1].id, retained.id);
  vm.runInNewContext("addAllCameras();", ctx);
  assert.equal(tiles.length, 3, "Add all must be idempotent");
});
