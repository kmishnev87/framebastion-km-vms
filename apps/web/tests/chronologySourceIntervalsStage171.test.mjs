import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import test from "node:test";
import { createCoalescedPlaybackResolver } from "../lib/coalescedPlaybackResolver.js";
import { reconcilePlaybackMembership } from "../lib/workspaceContinuity.js";
import * as archiveGroupPlayback from "../lib/archiveGroupPlayback.js";
import * as rangeCoverage from "../lib/archiveRangeCoverage.js";

const read = path => fs.readFileSync(new URL(`../${path}`, import.meta.url), "utf8");
const plain = source => source.replace(/^import\b[\s\S]*?;\r?\n/gm, "").replaceAll("export default ", "").replaceAll("export ", "");
const baseline = read("tests/stage14FinalArchiveOwnershipRecovery.test.mjs"), noop = () => {};
const utility = { assert, noop, vm };
vm.runInNewContext(baseline.slice(baseline.indexOf("function hooks("), baseline.indexOf("\nconst exportSource=")) + "\nthis.hooks=hooks;", utility);
const hooks = utility.hooks;
const turn = async () => { for (let i = 0; i < 6; i++) await new Promise(resolve => setImmediate(resolve)); };
const startMs = Date.UTC(2026, 10, 12, 17);
const response = (offset = 10, id = 1) => ({ has_video: true, rel_path: `synthetic-${id}.mkv`, segment_id: id,
  archive_root_id: "root", offset_sec: offset, duration_sec: 60, file_start: "2026-11-12T12:00:00", file_end: "2026-11-12T12:01:00" });

function sources(coverage = null, cameraCount = 1) {
  const requests = [];
  const ctx = { ...archiveGroupPlayback, ...rangeCoverage, AbortController, setTimeout, clearTimeout, createCoalescedPlaybackResolver, reconcilePlaybackMembership,
    apiFetch(path, options) { return new Promise((resolve, reject) => {
      requests.push({ path, signal: options.signal, body: options.body ? JSON.parse(options.body) : null, resolve, reject });
      options.signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
    }); } };
  let props = { tilesRef: { current: Array.from({ length: cameraCount }, (_, index) => ({
    id: index ? `tile${index}` : "tile", cameraId: String(index + 1),
  })) }, tileSourceKey: `fixture:${cameraCount}`, currentTs: new Date(startMs + 10000),
    isPlaying: false, isScrubbingRef: { current: false }, formatProductTimestampParam: date => date.toISOString(),
    rangeCoverageRef: { current: coverage } };
  const h = hooks(plain(read("lib/useChronologySources.js")), ctx, "useChronologySources", props);
  return { h, requests, tilesRef: props.tilesRef, update(patch) { props = { ...props, ...patch }; h.flush(props); } };
}

function resolveInitial(requests, firstId = 1) {
  for (const [index, request] of requests.entries()) {
    if (!request.body) request.resolve(response(10, firstId + index));
    else request.resolve({ items: request.body.items.map(({ camera_id }, i) => ({
      ...response(10, firstId + i), camera_id,
    })) });
  }
}

function pageControls(sources, targetMs) {
  const page = read("app/chronology/page.js");
  const section = (from, to) => page.slice(page.indexOf(from), page.indexOf(to));
  const starts = [];
  const context = {
    Date, getNow: () => new Date(targetMs), currentTsRef: { current: new Date(targetMs) },
    tilesRef: sources.tilesRef, workspaceSession: "test-session", workspaceGenerationRef: { current: 1 },
    getAuthToken: () => context.workspaceSession, eventPlaybackRef: { current: null },
    activeSeekActionRef: { current: null }, seekActionIdRef: { current: 0 }, playRequested: false,
    recordingJumpRef: { current: null }, setRecordingJumpDirection: noop,
    playbackResolverRef: sources.h.result.playbackResolverRef, playbackMapRef: sources.h.result.playbackMapRef,
    resolvePlaybackForTimestamp: (...args) => sources.h.result.resolvePlaybackForTimestamp(...args),
    formatProductTimestampParam: date => date.toISOString(),
    commitCurrentTimestamp: date => { context.currentTsRef.current = date; },
    startPlaybackCoordinator: args => { starts.push([args.targetTs, args.shouldResume]); return { id: "coordinator" }; },
    cancelPlaybackCoordinator: noop, setIsPlaying: noop, setIsTimelinePreviewing: noop, setEventSeek: noop,
    invalidateLoadedRangesWindow: noop, eventPreparing: false,
    setEventPreparing(value) { context.eventPreparing = value; },
  };
  vm.runInNewContext(section("  function isWorkspaceCurrent(", "  async function loadCameras(")
    + section("  function cancelRecordingJump(", "  function addTile(")
    + section("  function handlePlay(", "  function formatDateTimeLocalInput(")
    + section("  async function handleTimelineSelect(", "  function handleZoomOut("), context);
  sources.update({ getEventPlaybackAt: ms => context.getEventPlaybackAt(ms),
    currentTsRef: context.currentTsRef, captureWorkspaceLookup: () => context.captureWorkspaceLookup() });
  return { context, starts };
}

test("same-segment playback and seeks preserve source identity without per-second lookups", async () => {
  const a = sources(); a.requests[0].resolve(response()); await turn(); a.h.flush();
  const key = a.h.result.playbackMap.tile.playbackKey;
  a.update({ isPlaying: true }); await turn(); a.h.flush();
  for (let i = 11; i < 20; i++) { a.update({ currentTs: new Date(startMs + i * 1000) }); await turn(); a.h.flush(); }
  assert.equal(a.requests.length, 1);
  const seek = a.h.result.resolvePlaybackForTimestamp("synthetic", false, false, startMs + 40250);
  await seek; a.h.flush();
  assert.equal(a.requests.length, 1);
  assert.equal(a.h.result.playbackMap.tile.offsetSec, 40.25);
  assert.equal(a.h.result.playbackMap.tile.playbackKey, key);
  a.h.unmount();
});

test("event handoff overrides an overlapping cached file only on the event camera and only for this seek", async () => {
  const a = sources(null, 2);
  resolveInitial(a.requests);
  await turn(); a.h.flush();
  const reference = "segment:3:root:root";
  const eventSeek = a.h.result.resolvePlaybackForTimestamp("synthetic", false, false, startMs + 10000,
    { cameraId: "1", playbackRef: reference });
  assert.equal(a.requests.length, 2);
  const lookup = new URL(a.requests[1].path, "https://fixture.test");
  assert.equal(lookup.searchParams.get("playback_ref"), reference);
  assert.equal(lookup.searchParams.get("camera_id"), "1");
  a.requests[1].resolve({ ...response(0, 3), playback_ref: reference });
  await eventSeek; a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.segmentId, 3);
  assert.equal(a.h.result.playbackMap.tile1.segmentId, 2);

  const later = a.h.result.resolvePlaybackForTimestamp("manual", false, false, startMs + 90000);
  assert.equal(a.requests.length, 3);
  const group = a.requests[2];
  assert.deepEqual(group.body.items, [{ camera_id: 1 }, { camera_id: 2 }]);
  group.resolve({ items: group.body.items.map(({ camera_id }) => ({ camera_id, has_video: false })) });
  await later; a.h.unmount();
});

test("a disappeared event file does not fall back to an unrelated cached file", async () => {
  const a = sources();
  a.requests[0].resolve(response(10, 1)); await turn(); a.h.flush();
  const seek = a.h.result.resolvePlaybackForTimestamp("event", false, false, startMs + 10000,
    { cameraId: "1", playbackRef: "segment:3:root:root" });
  assert.equal(a.requests.length, 2);
  a.requests[1].reject(new Error("Gone"));
  await seek; a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.hasVideo, false);
  assert.equal(a.h.result.playbackMap.tile.lookupState, "error");
  a.h.unmount();
});

test("Play after a failed event seek retries its exact file, then starts against that file", async () => {
  const a = sources(null, 2), ms = startMs + 10000;
  try {
    resolveInitial(a.requests); await turn(); a.h.flush();
    const { context, starts } = pageControls(a, ms);
    const playbackRef = "segment:3:root:root", target = new Date(ms);
    const seek = context.handleTimelineSelect(target, true, { cameraId: "1", playbackRef });
    assert.equal(a.requests.length, 2);
    a.requests[1].reject(new Error("Temporary outage")); await seek; a.h.flush();
    assert.equal(a.h.result.playbackMap.tile.hasVideo, false);
    assert.equal(starts.length, 0);

    // Reactive holds at the same instant must not silently replace the event
    // file either. Playback of the second camera can keep its cached source.
    const hold = a.h.result.resolvePlaybackForTimestamp(target.toISOString(), false, false, ms);
    assert.equal(a.requests.length, 3);
    assert.equal(new URL(a.requests[2].path, "https://fixture.test").searchParams.get("playback_ref"), playbackRef);
    a.requests[2].reject(new Error("Still unavailable")); await hold; a.h.flush();
    assert.equal(a.h.result.playbackMap.tile1.segmentId, 2);

    context.handlePause();
    const play = context.handlePlay();
    assert.equal(a.requests.length, 4);
    const lookup = new URL(a.requests[3].path, "https://fixture.test");
    assert.equal(lookup.searchParams.get("playback_ref"), playbackRef);
    assert.equal(lookup.searchParams.get("camera_id"), "1");
    assert.equal(starts.length, 0);
    a.requests[3].resolve({ ...response(0, 3), playback_ref: playbackRef }); await play; a.h.flush();
    assert.equal(a.h.result.playbackMap.tile.segmentId, 3);
    assert.equal(a.h.result.playbackMap.tile1.segmentId, 2);
    assert.deepEqual(starts, [[target.toISOString(), true]]);
    a.update({ isPlaying: true }); await turn();
    assert.equal(a.requests.length, 4); // A verified exact source is not fetched again on a same-position tick.
  } finally { a.h.unmount(); }
});

test("an event retry belongs to its selected instant, tile and workspace; manual seek discards it", async () => {
  const a = sources(), ms = startMs + 10000;
  try {
    a.requests[0].resolve(response()); await turn(); a.h.flush();
    const { context, starts } = pageControls(a, ms);
    assert.equal(context.getEventPlaybackAt(undefined), null);
    const target = new Date(ms), playbackRef = "segment:3:root:root";
    const seek = context.handleTimelineSelect(target, true, { cameraId: "1", playbackRef });
    a.requests[1].resolve({ has_video: false, availability_status: "root_unavailable" }); await seek; a.h.flush();
    assert.equal(context.getEventPlaybackAt(ms)?.playbackRef, playbackRef);
    assert.equal(context.getEventPlaybackAt(ms + 1), null);
    assert.equal(starts.length, 0);

    context.workspaceGenerationRef.current += 1;
    assert.equal(context.getEventPlaybackAt(ms), null);
    context.workspaceGenerationRef.current -= 1;
    const chosenTiles = context.tilesRef.current;
    context.tilesRef.current = [{ id: "different-tile", cameraId: "1" }];
    assert.equal(context.getEventPlaybackAt(ms), null);
    context.tilesRef.current = chosenTiles;

    const manual = context.handleTimelineSelect(target, false);
    assert.equal(context.getEventPlaybackAt(ms), null);
    assert.equal(a.requests.length, 3);
    assert.ok(!a.requests[2].path.includes("playback_ref"));
    a.requests[2].resolve(response()); await manual; a.h.flush();
    assert.deepEqual(starts, [[target.toISOString(), false]]);
  } finally { a.h.unmount(); }
});

for (const change of ["add-before", "add-after", "remove"]) {
  test(`event playback survives a separate membership change: ${change}`, async () => {
    const a = sources(null, change === "remove" ? 2 : 1);
    const ms = startMs + 10_000, target = new Date(ms), playbackRef = "segment:3:root:root";
    try {
      resolveInitial(a.requests, 20);
      await turn(); a.h.flush();
      const { context, starts } = pageControls(a, ms);
      const seek = context.handleTimelineSelect(target, true, { cameraId: "1", playbackRef });
      const exact = a.requests.at(-1);
      assert.ok(decodeURIComponent(exact.path).includes(playbackRef));
      assert.equal(context.eventPreparing, true);
      a.tilesRef.current = change === "remove" ? [a.tilesRef.current[0]]
        : [...a.tilesRef.current, { id: "new-tile", cameraId: "2" }];
      a.update({ tileSourceKey: change });
      assert.equal(exact.signal.aborted, false);
      const other = change === "remove" ? null : a.requests.at(-1);
      if (other) assert.notEqual(other, exact);
      if (change === "add-before") { other.resolve(response(10, 40)); await turn(); a.h.flush(); }
      exact.resolve({ ...response(6, 3), playback_ref: playbackRef });
      await seek; a.h.flush();
      if (change === "add-after") { other.resolve(response(10, 40)); await turn(); a.h.flush(); }
      assert.equal(context.eventPreparing, false);
      assert.equal(a.h.result.playbackMap.tile.segmentId, 3);
      assert.equal(a.h.result.playbackMap["new-tile"]?.segmentId, other ? 40 : undefined);
      assert.equal(a.h.result.playbackMap.tile1, undefined);
      assert.deepEqual(starts, [[target.toISOString(), true]]);
    } finally { a.h.unmount(); }
  });
}

test("a new account invalidates a late event response even before the tile list rerenders", async () => {
  const a = sources();
  const ms = startMs + 10_000;
  try {
    a.requests[0].resolve(response(10, 20)); await turn(); a.h.flush();
    const { context, starts } = pageControls(a, ms);
    const playbackRef = "segment:3:root:root";
    const seek = context.handleTimelineSelect(new Date(ms), true, { cameraId: "1", playbackRef });
    context.getAuthToken = () => "different-test-session";
    a.requests[1].resolve({ ...response(6, 3), playback_ref: playbackRef });
    await seek; a.h.flush();
    assert.equal(a.h.result.playbackMap.tile.segmentId, 20);
    assert.equal(context.eventPreparing, false);
    assert.equal(starts.length, 0);
  } finally { a.h.unmount(); }
});

for (const count of [6, 16]) {
  test(`cold group of ${count} cameras resolves matching sources and grants in one HTTP request`, async () => {
    const a = sources(null, count);
    assert.equal(a.requests.length, 1);
    const batch = a.requests[0];
    assert.equal(batch.path, "/chronology/playback/batch");
    assert.equal(batch.body.items.length, count);
    batch.resolve({ items: batch.body.items.map(({ camera_id }) => camera_id === count
      ? { camera_id, has_video: false }
      : { ...response(10, camera_id), camera_id, media_token: `grant-${camera_id}`, expires_in: 300 }) });
    await turn(); a.h.flush();
    assert.equal(a.h.result.playbackMap.tile.batchGrant.token, "grant-1");
    assert.equal(a.h.result.playbackMap.tile1.batchGrant.token, "grant-2");
    assert.equal(a.h.result.playbackMap[`tile${count - 1}`].batchGrant, null);
    a.h.unmount();
  });
}

test("a server without the batch route falls back once without losing camera identity", async () => {
  const a = sources(null, 2);
  a.requests[0].reject(Object.assign(new Error("Previous server"), { status: 404 }));
  await turn();
  assert.equal(a.requests.length, 3);
  resolveInitial(a.requests.slice(1), 20); await turn(); a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.segmentId, 20);
  assert.equal(a.h.result.playbackMap.tile1.segmentId, 21);
  const seek = a.h.result.resolvePlaybackForTimestamp("cold", true, false, startMs + 120000);
  assert.equal(a.requests.length, 5);
  assert.equal(a.requests.filter(request => request.body).length, 1);
  resolveInitial(a.requests.slice(3), 30); await seek; a.h.unmount();
});

test("the player uses windowed reads with either grant and leaves the download URL unwindowed", async () => {
  const source = read("components/ArchiveTilePlayer.js");
  const start = source.indexOf("  async function buildMediaUrl(");
  const end = source.indexOf("  async function handleUnsupportedDownload(", start);
  let issued = 0;
  const playback = { cameraId: "7", relPath: "test.mkv", segmentId: 9, archiveRootId: "fixture-root",
    batchGrant: { token: "fixture-batch", expiresAt: Date.now() + 60_000 } };
  const context = { playback, URLSearchParams, issueChronologyMediaToken: async () => "fixture-refreshed-" + ++issued };
  vm.runInNewContext(source.slice(start, end) + "\nthis.build = buildMediaUrl;", context);
  const first = new URL(await context.build(undefined, { useBatchGrant: true, windowed: true }), "https://fixture.test");
  assert.equal(first.searchParams.get("media_token"), "fixture-batch");
  assert.equal(first.searchParams.get("browser_window"), "true");
  assert.equal(issued, 0);
  const recovered = new URL(await context.build(undefined, { windowed: true }), "https://fixture.test");
  assert.equal(recovered.searchParams.get("media_token"), "fixture-refreshed-1");
  assert.equal(recovered.searchParams.get("browser_window"), "true");
  playback.batchGrant.expiresAt = Date.now();
  assert.match(await context.build(undefined, { useBatchGrant: true, windowed: true }), /media_token=fixture-refreshed-2/);
  const download = new URL(await context.build(), "https://fixture.test");
  assert.equal(download.searchParams.get("media_token"), "fixture-refreshed-3");
  assert.equal(download.searchParams.has("browser_window"), false);
});

test("a confirmed historical gap does not poll per tick and warms its next file without starting early", async () => {
  const boundary = startMs + 50_000;
  const fixture = { from: startMs, to: startMs + 120_000, at: Date.now(),
    items: { "1": [[boundary, boundary + 45_000]] } };
  const a = sources(fixture);
  a.requests[0].resolve({ has_video: false }); await turn(); a.h.flush();
  a.update({ isPlaying: true });
  for (const offset of [14, 18, 22, 26, 30, 34, 38, 42]) {
    a.update({ currentTs: new Date(startMs + offset * 1000) }); await turn(); a.h.flush();
  }
  assert.equal(a.requests.length, 1);
  a.update({ currentTs: new Date(startMs + 46_000) }); await turn(); a.h.flush();
  assert.equal(a.requests.length, 2);
  assert.ok(decodeURIComponent(a.requests[1].path).includes(new Date(boundary).toISOString()));
  a.requests[1].resolve(response(0, 2)); await turn(); a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.hasVideo, false);
  a.update({ currentTs: new Date(boundary) }); await turn(); a.h.flush();
  assert.equal(a.requests.length, 2);
  assert.equal(a.h.result.playbackMap.tile.segmentId, 2);
  a.h.unmount();
});

test("only complete fresh archive ranges can prove a gap or limit the empty shared clock", () => {
  const now = 10_000;
  const boundary = startMs + 50_000;
  const window = { fromMs: startMs, toMs: startMs + 10 * 60_000 };
  const result = rangeCoverage.archiveRangeCoverage({
    observed_at_system: new Date(startMs + 15 * 60_000).toISOString(),
    items: {
      1: { coverage_complete: true, ranges: [{ start_system: new Date(boundary).toISOString(),
        end_system: new Date(boundary + 1500).toISOString() }] },
      2: { coverage_complete: false, ranges: [] },
    },
  }, window, now);
  assert.equal(rangeCoverage.knownArchiveGap(result, "2", startMs, now), null);
  assert.equal(rangeCoverage.knownArchiveGap(result, "1", startMs, now + 60_000), null);
  assert.equal(rangeCoverage.limitEmptyArchiveAdvance(result, ["1", "2"], boundary - 1_000, boundary + 3_000, now), boundary);
  assert.equal(rangeCoverage.knownArchiveGap(result, "1", startMs + 6 * 60_000, now), null);
  assert.equal(rangeCoverage.archiveLookupBackoff({ lookupState: "error", lookupFailures: 4 }, now).retryAfterMs, now + 30_000);
});

for (const speed of [1, 4]) test(`six cameras make no additional playback queries during a known 30-second gap at ${speed}x`, async () => {
  const known = { from: startMs, to: startMs + 150_000, at: Date.now(),
    items: Object.fromEntries(Array.from({ length: 6 }, (_, i) => [String(i + 1), []])) };
  const a = sources(known, 6);
  assert.equal(a.requests.length, 1);
  const group = a.requests[0];
  group.resolve({ items: group.body.items.map(({ camera_id }) => ({ camera_id, has_video: false })) });
  await turn(); a.h.flush();
  a.update({ isPlaying: true }); await turn(); a.h.flush();
  for (let tick = 1; tick <= 30; tick++) {
    a.update({ currentTs: new Date(startMs + 10_000 + tick * speed * 1000) }); await turn(); a.h.flush();
  }
  assert.equal(a.requests.length, 1);
  a.h.unmount();
});

test("crossing a segment boundary resolves the next file and preserves its exact time anchor", async () => {
  const a = sources(); a.requests[0].resolve(response()); await turn(); a.h.flush();
  const seek = a.h.result.resolvePlaybackForTimestamp("synthetic-next", false, false, startMs + 60000);
  assert.equal(a.requests.length, 2);
  a.requests[1].resolve(response(0, 2)); await seek; a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.sourceStartMs, startMs + 60000);
  assert.equal(a.h.result.playbackMap.tile.segmentId, 2);
  assert.equal(a.h.result.playbackMap.tile.offsetSec, 0);
  a.h.unmount();
});

test("network failure is an explicit lookup error, never a confirmed gap", async () => {
  const a = sources(); a.requests[0].reject(new Error("synthetic network loss")); await turn(); a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.lookupState, "error");
  assert.equal(archiveGroupPlayback.confirmedArchiveEmpty(a.h.result.playbackMap.tile), false);
  a.h.unmount();
});

test("a failed forced metadata refresh cannot erase a still-valid buffered source", async () => {
  const a = sources(); a.requests[0].resolve(response()); await turn(); a.h.flush();
  const before = a.h.result.playbackMap.tile;
  const refresh = a.h.result.resolvePlaybackForTimestamp("synthetic", true, false, startMs + 10000);
  a.requests[1].reject(new Error("synthetic timeout")); await refresh; a.h.flush();
  assert.equal(a.h.result.playbackMap.tile, before);
  a.h.unmount();
});

test("a new timestamp cancels the old lookup and late old metadata cannot win", async () => {
  const a = sources();
  const seek = a.h.result.resolvePlaybackForTimestamp("synthetic-new", false, false, startMs + 30250);
  assert.equal(a.requests[0].signal.aborted, true);
  a.requests[1].resolve(response(30.25)); await seek; a.h.flush();
  a.requests[0].resolve(response(10, 99)); await turn(); a.h.flush();
  assert.equal(a.h.result.playbackMap.tile.segmentId, 1);
  assert.equal(a.h.result.playbackMap.tile.sourceStartMs, startMs);
  a.h.unmount();
});

const archive = read("components/ArchiveTilePlayer.js");
const archiveComponent = archive.slice(archive.indexOf("export default function ArchiveTilePlayer("), archive.lastIndexOf("\n  return (")).replace("export default ", "") + "\nreturn {status};\n}";
const harness = { vm, read, plain, archiveComponent, hooks, noop, archiveGroupPlayback, URLSearchParams, AbortController };
vm.runInNewContext(baseline.slice(baseline.indexOf("function archiveHarness(){"), baseline.indexOf("\nawait check('F08")) + "\nthis.make=archiveHarness;", harness);

test("a late playable frame completes preparation even after its timeout; no fabricated ready", async () => {
  const a = harness.make();
  a.video.buffered = { length: 1, start: () => 0, end: () => 600 };
  a.operation("late");
  a.update({ coordination: { operationId: "late", releaseState: "holding", shouldResume: true } });
  a.requests[0].resolve("SYNTHETIC_ONLY"); await turn(); a.h.flush();
  a.video.emit("loadedmetadata", 1); a.h.flush();
  const timeout = [...a.timers.entries()].find(([, value]) => value.delay === 6000);
  assert.ok(timeout); a.timers.delete(timeout[0]); timeout[1].fn(); a.h.flush();
  assert.equal(a.h.result.status, "loading");
  assert.equal(a.states.at(-1).state, "timeout");
  a.video.emit("canplay", 3); a.h.flush();
  assert.equal(a.h.result.status, "ready");
  assert.equal(a.states.at(-1).state, "ready");
  assert.equal(a.requests.length, 1);
  a.h.unmount();
});

test("the real media element is retained across source changes and the last-frame layer is present", () => {
  const video = archive.slice(archive.indexOf("        <video"), archive.indexOf("        <AdaptiveVideoCanvas"));
  assert.doesNotMatch(video, /key=\{playback/);
  assert.match(video, /archiveHeldFrame/);
});

test("small same-file seeks cannot stick between seek and readiness tolerances", () => {
  const code = archive.slice(archive.indexOf("  function safeTargetTimeForVideo"),
    archive.indexOf("  useEffect(() => {", archive.indexOf("  function safeTargetTimeForVideo")));
  for (const delta of [0.21, 0.25, 0.34, -0.21, -0.25, -0.34]) {
    const states = [], timers = new Map();
    const video = { readyState: 4, currentTime: 10, duration: 60, pause: noop,
      addEventListener: noop, removeEventListener: noop };
    const ctx = { ...archiveGroupPlayback, resumePresentation: noop,
      videoRef: { current: video }, prepareSequenceRef: { current: 0 }, prepareCancelRef: { current: null },
      coordinationRef: { current: { operationId: "small-seek", releaseState: "holding", shouldResume: false } },
      playIntentRef: { current: false }, playbackRateRef: { current: 1 },
      sampleVideoDimensions: noop, setStatus: state => states.push(state), reportTileState: noop,
      setTimeout: fn => { timers.set(1, fn); return 1; }, clearTimeout: id => timers.delete(id),
      setInterval: fn => { timers.set(2, fn); return 2; }, clearInterval: id => timers.delete(id) };
    vm.runInNewContext(code + "\nthis.prepare=prepareVideoAtTarget;", ctx);
    ctx.prepare({ targetTime: 10 + delta });
    assert.equal(video.currentTime, 10 + delta);
    assert.equal(states.at(-1), "ready");
    assert.equal(timers.size, 0);
  }
});
