import assert from "node:assert/strict";
import test from "node:test";
import vm from "node:vm";
import { readProductSourceFile } from "./helpers/readProductSources.mjs";
import { chronologyClockFields, chronologyInputValue, chronologyPlayableBoundary, chronologyTimestampParam,
  chronologyRangeMilliseconds } from "../lib/chronologyTime.js";
import { timelineAxis, timelineScale } from "../lib/chronologyTimelineScale.js";
import { archiveRangeCoverage, knownArchiveGap } from "../lib/archiveRangeCoverage.js";

const FALL = ["2026-10-25T00:15:00.750Z", "2026-10-25T01:15:00.750Z"];
const BERLIN = "Europe/Berlin";
const VIEW = "2026-10-25T02:15:00";

test("a calendar label cannot replace either offset or milliseconds", () => {
  assert.equal(chronologyTimestampParam(VIEW), "");
  assert.equal(chronologyTimestampParam("2026-10-25T02:15:00.750+01:00"), FALL[1]);
  for (const instant of FALL) {
    assert.equal(chronologyTimestampParam(instant), instant);
    assert.equal(chronologyInputValue(instant, BERLIN), VIEW);
  }
  assert.deepEqual(chronologyClockFields(FALL[1], "Asia/Yekaterinburg"), { date: "2026-10-25", time: "06:15:00" });
  assert.equal(chronologyPlayableBoundary("2026-10-25T01:15:00.750001Z").toISOString(), "2026-10-25T01:15:00.751Z");
  assert.deepEqual(chronologyRangeMilliseconds({ start: FALL[0], end: FALL[1], start_system: VIEW, end_system: VIEW }),
    FALL.map(Date.parse));
});

test("Berlin's repeated hour presents two distinct positions, spring has no nonexistent hour, and Nepal retains clock-aligned ticks", () => {
  const fall = timelineAxis(Date.parse(FALL[1]), timelineScale("3h"), BERLIN);
  const ticks = fall.axisMarks.filter(mark => mark.tickLabel?.primary === "02:15");
  assert.deepEqual(ticks.map(mark => new Date(mark.ms).toISOString()),
    ["2026-10-25T00:15:00.000Z", "2026-10-25T01:15:00.000Z"]);
  assert.ok(ticks[0].leftPct < ticks[1].leftPct);
  const spring = timelineAxis(Date.parse("2026-03-29T01:00:00Z"), timelineScale("3h"), BERLIN);
  assert.ok(!spring.axisMarks.some(mark => /^02:/.test(mark.tickLabel?.primary || "")));
  assert.ok(spring.axisMarks.some(mark => mark.tickLabel?.primary === "03:00"));
  const nepal = timelineAxis(Date.parse(FALL[1]), timelineScale("12h"), "Asia/Kathmandu");
  assert.ok(nepal.axisMarks.filter(mark => mark.isMajor).every(mark => mark.tickLabel.primary.endsWith(":00")));
});

test("archive gaps and playback targets share real UTC across the repeated hour", () => {
  const a = Date.parse(FALL[0]), b = Date.parse(FALL[1]);
  const coverage = archiveRangeCoverage({ observed_at: "2026-10-25T02:30:00Z", items: {
    1: { coverage_complete: true, ranges: [{ start: FALL[1], end: "2026-10-25T01:20:00Z",
      start_system: VIEW, end_system: "2026-10-25T02:20:00" }] },
  } }, { fromMs: a - 1000, toMs: b + 300000 }, b);
  assert.deepEqual(knownArchiveGap(coverage, "1", a, b), { next: b });
  assert.equal(knownArchiveGap(coverage, "1", b, b), null);
});

const page = readProductSourceFile(new URL("../app/chronology/page.js", import.meta.url), "utf8");
const interval = (from, to) => page.slice(page.indexOf(from), page.indexOf(to));

function recordingJumpContext(position, apiFetch) {
  const context = { Date, URLSearchParams, AbortController, setTimeout, clearTimeout,
    chronologyPlayableBoundary, formatProductTimestampParam: chronologyTimestampParam,
    currentTsRef: { current: new Date(position) }, tilesRef: { current: [{ cameraId: 1 }, { cameraId: 2 }] },
    seekActionIdRef: { current: 1 }, workspaceGenerationRef: { current: 1 }, workspaceSession: "fixture",
    recordingJumpRef: { current: null }, isWorkspaceCurrent: () => true,
    setRecordingJumpDirection(value) { context.busy = value; },
    setOperationToast(value) { context.toast = value; },
    TEXT: { noPreviousRecording: "No earlier recording" }, selected: null, apiFetch,
    handleTimelineSelect(value) { context.selected = value; },
  };
  return context;
}

const jump = (direction, context) => vm.runInNewContext(
  interval("  async function handleRecordingJump(", "  async function seekBySeconds(")
  + `\nhandleRecordingJump(${JSON.stringify(direction)})`, context);

test("recording jumps use UTC in each direction across the repeated hour", async () => {
  for (const [direction, cursor, reached] of [
    ["next", "2026-10-25T00:55:00.250Z", FALL[1]],
    ["previous", "2026-10-25T01:05:00.250Z", FALL[0]],
  ]) {
    const context = recordingJumpContext(cursor, (url) => {
      const request = new URL(url, "http://test");
      assert.equal(request.pathname, `/chronology/${direction}-recording`);
      assert.equal(request.searchParams.get(direction === "previous" ? "before" : "after"), cursor);
      assert.equal(request.searchParams.get("camera_ids"), "1,2");
      return { [direction]: { timestamp_utc: reached, timestamp_system: VIEW } };
    });
    await jump(direction, context);
    assert.deepEqual(context.selected, new Date(reached));
    assert.equal(context.busy, null);
    assert.equal(context.toast, undefined);
  }
});

test("a previous-recording lookup without a match keeps the cursor in place", async () => {
  const context = recordingJumpContext(FALL[1], () => ({ previous: null }));
  await jump("previous", context);
  assert.equal(context.selected, null);
  assert.equal(context.toast.title, "No earlier recording");
  assert.equal(context.busy, null);
});

test("recording jumps serialize the search and ignore results for a changed camera selection", async () => {
  let resolve;
  let calls = 0;
  const context = recordingJumpContext(FALL[1], () => {
    calls++;
    return new Promise((done) => { resolve = done; });
  });
  const pending = jump("previous", context);
  assert.equal(context.busy, "previous");
  await jump("next", context);
  assert.equal(calls, 1);
  context.tilesRef.current.pop();
  resolve({ previous: { timestamp_utc: FALL[0] } });
  await pending;
  assert.equal(context.selected, null);
  assert.equal(context.busy, null);
});

test("event routes, the download and the regular ranges use the explicit UTC contract", () => {
  assert.match(page, /onTarget: \(target, stillCurrent\) => \{\s*const instant = chronologyPlayableBoundary\(target.timestamp_utc\)/);
  assert.match(page, /function openWorkspaceEvent[\s\S]*const date = chronologyPlayableBoundary\(target.timestamp_utc\)/);
  assert.match(page, /handleTimelineSelect\(eventSeek.date, true, eventSeek\)/);
  assert.match(page, /startChronologyCurrentRecordingDownload\(cameraId, timestamp, playback, operation\)/);
  const quickDownload = interval("  function quickDownloadTimestamp(", "  async function startQuickDownloadForCamera(");
  const context = { timelineTs: new Date(FALL[1]), formatProductTimestampParam: chronologyTimestampParam };
  assert.equal(vm.runInNewContext(quickDownload + "\nquickDownloadTimestamp()", context), FALL[1]);
});

test("the actual event callback and timeline selection send the same millisecond UTC to playback", async () => {
  const noOp = () => {};
  const context = {
    Date, chronologyPlayableBoundary, formatProductTimestampParam: chronologyTimestampParam,
    target: { camera_id: 1, camera_name: "Test Camera", timestamp_utc: FALL[1], timestamp_system: VIEW,
      playback_ref: "segment:15:root:test" },
    cameraMap: new Map(), tiles: [], nextZIndex: () => 1, tilesRef: { current: [{ id: "event-1", cameraId: "1" }] },
    eventCameraRef: { current: null }, eventSeek: null, seekActionIdRef: { current: 1 }, eventPlaybackRef: { current: null },
    workspaceSession: "fixture", workspaceGenerationRef: { current: 1 }, isWorkspaceCurrent: () => true,
    playbackMapRef: { current: { "event-1": { hasVideo: true } } },
    startSeekAction: intent => ({ id: 1, shouldResume: intent }), setIsPlaying: noOp, setEventPreparing: noOp,
    showWorkspaceError: () => assert.fail("unexpected event error"), invalidateSeekActions: noOp,
    cancelPlaybackCoordinator: noOp, setCameras: noOp, setTiles: noOp,
    eventViewRef: { current: false },
    workspaceLayout: { add([tile], {done,valid}) {
      assert.equal(tile.cameraId, "1"); assert.ok(valid()); done();
    } },
    setEventSeek(seek) { context.eventSeek = seek; },
    setIsTimelinePreviewing: noOp, invalidateLoadedRangesWindow: noOp,
    commitCurrentTimestamp(ts) { assert.equal(ts.toISOString(), FALL[1]); },
    async resolvePlaybackForTimestamp(ts, reload, automatic, ms, eventSource) {
      assert.equal(ts, FALL[1]); assert.equal(ms, Date.parse(FALL[1]));
      assert.equal(reload || automatic, false);
      assert.equal(eventSource.cameraId, "1");
      assert.equal(eventSource.playbackRef, "segment:15:root:test");
      return { applied: true };
    },
    startPlaybackCoordinator({ targetTs, shouldResume }) {
      assert.equal(targetTs, FALL[1]); assert.equal(shouldResume, true);
    },
  };
  const callback = interval("    onTarget: (target, stillCurrent)", "\n  });\n\n  function openWorkspaceEvent");
  const eventLookup = interval("  function getEventPlaybackAt(", "  async function loadCameras(");
  const seek = "  async function handleTimelineSelect(";
  const selection = interval(seek, "  function handleZoomOut(");
  await vm.runInNewContext("({" + callback + "}).onTarget(target, () => true);\n"
    + eventLookup + selection + "\nhandleTimelineSelect(eventSeek.date, true, eventSeek)", context);
  assert.equal(context.eventSeek.date.toISOString(), FALL[1]);
});
