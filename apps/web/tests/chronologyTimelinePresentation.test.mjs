import assert from "node:assert/strict";
import test from "node:test";
import { chronologyRangeMilliseconds } from "../lib/chronologyTime.js";
import { indexTimelineRanges, timeBound, timelineLabelCandidates, timelineRangeBounds,
  timelineRangesBetween, timelineRenderWindow } from "../lib/chronologyTimelinePresentation.js";
import { timelineAxis, timelineScale, recordingRangeTarget } from "../lib/chronologyTimelineScale.js";

test("120 cursor updates reuse the dates of 3,000 recordings and keep exclusive ends", () => {
  const base = Date.parse("2026-11-20T10:00:00Z");
  const spans = Array.from({length: 3000}, (_, i) => [base + 2000*i, base + 2000*i + 1100 + i%5*3000]);
  const ranges = spans.map(([start, end]) => ({start: new Date(start).toISOString(), end: new Date(end).toISOString()}));
  let parses = 0;
  const indexed = indexTimelineRanges({"8": { ranges }}, range => {
    parses++;
    return chronologyRangeMilliseconds(range);
  }).get("8");
  for (let i=0; i<120; i++) {
    const start = base + 100*i, end = start + 5000;
    const expected = spans.flatMap(([a,b], j) => a<end && b>start ? [j] : []);
    const [first, last] = timelineRangeBounds(indexed, start, end);
    assert.equal(first<last, expected.length>0);
    assert.deepEqual(timelineRangesBetween(indexed, start, end).map(item => item.index), expected);
  }
  assert.equal(parses, 3000);
  assert.equal(recordingRangeTarget(base, base+1, 0.99), base);
});

test("bounded pan preserves exact UTC mapping and produces both repeated local hours", () => {
  const interior = Date.parse("2026-11-01T06:12:35Z");
  const zoom = timelineScale("3h"), span = zoom.hours * 3600000;
  const camera = "America/New_York";
  for (const ms of [interior, interior + 14_700, interior + 55_000, interior - 190_443]) {
    const model = timelineRenderWindow(ms, span);
    const padded = timelineAxis(model.center, { ...zoom, hours: zoom.hours + model.padding/3600000 }, camera);
    const reference = timelineAxis(ms, zoom, camera);
    const marks = padded.axisMarks.filter(mark => mark.ms >= reference.startMs && mark.ms <= reference.endMs);
    assert.deepEqual(marks.map(mark => [mark.ms, mark.tickLabel]), reference.axisMarks.map(mark => [mark.ms, mark.tickLabel]));
    for (let i=0; i<marks.length; i++) {
      assert.ok(Math.abs((marks[i].ms-model.base)/span*100 + model.shiftPct - reference.axisMarks[i].leftPct) < 1e-8);
    }
    const major = padded.axisMarks.filter(mark => mark.isMajor);
    const first = timeBound(major, reference.startMs + span*28/900, mark => mark.ms);
    const end = timeBound(major, reference.endMs - span*28/900, mark => mark.ms, true);
    for (const label of timelineLabelCandidates(major, 900, span, first, end)) {
      assert.ok(label >= reference.startMs + span*28/900 && label <= reference.endMs - span*28/900);
    }
  }
});
