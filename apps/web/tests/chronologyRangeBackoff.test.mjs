import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import vm from "node:vm";
import { mergeTimelineRangeResponses } from "../lib/archiveRangeCoverage.js";
import { timelineRangeFetchPlan, timelineRangeRetry, timelineRangeWindow, timelineRangeWindowCovers, timelineRangesNeedReload } from "../lib/workspaceContinuity.js";

const page = readFileSync(new URL("../app/chronology/page.js", import.meta.url), "utf8");
const start = page.lastIndexOf("  useEffect(() => {", page.indexOf("    async function loadRanges()"));
const effect = page.slice(start, page.indexOf("  useEffect(", start + 4));
const flush = async () => { for (let tick = 0; tick < 6; tick++) await Promise.resolve(); };

function harness({ hangFirst = false } = {}) {
  let now = 0, sequence = 0, fail = true;
  const timers = new Map(), attempts = [];
  const env = {
    useEffect: fn => fn(), AbortController, Date: class extends Date { static now() { return now; } },
    setTimeout(fn, delay) { timers.set(++sequence, [fn, now + delay]); return sequence; },
    clearTimeout(id) { timers.delete(id); },
    setRangeRetryRevision() { tick(); }, rangeRetryRevision: 0,
    workspaceSession: "fixture", currentTs: new Date(0), selectedCameraIds: [1, 2, 3, 4, 5, 6], selectedCameraKey: "1,2,3,4,5,6", rangesZoomKey: "24h",
    ZOOM_HOURS: { "24h": 24, "1h": 1 }, formatProductTimestampParam: date => date.toISOString(),
    isScrubbingRef: { current: false }, rangesInFlightRef: { current: null }, rangesRequestIdRef: { current: 0 },
    loadedRangesWindowRef: { current: null }, failedRangesRef: { current: null }, rangeRetryTimerRef: { current: null },
    rangeCoverageRef: { current: { before: true } }, setRangesData() {}, setRangesLoading() {}, setRangesError() {},
    mergeTimelineRangeResponses, timelineRangeFetchPlan, timelineRangeRetry, timelineRangeWindow, timelineRangeWindowCovers, timelineRangesNeedReload,
    archiveRangeCoverage: value => value.coverage,
    async apiFetch(url, { signal }) {
      attempts.push([now, url]);
      if (hangFirst && attempts.length === 1) {
        return new Promise((_, reject) => signal.addEventListener("abort", () => reject(new Error("aborted")), { once: true }));
      }
      if (fail) throw new Error("synthetic 503");
      return { items: Object.fromEntries(env.selectedCameraIds.map(id => [id, { coverage_complete: true, ranges: [] }])),
        observed_at: new Date(now).toISOString(), timezone: { id: "UTC" }, coverage: { finalized: true } };
    },
  };
  const context = vm.createContext(env);
  function tick() { vm.runInContext(effect, context); }
  return {
    env, attempts, tick, recover() { fail = false; },
    time(value, monitor) {
      now = value;
      if (monitor !== null) { env.currentTs = new Date(monitor); tick(); }
      for (const [id, [callback, due]] of timers) if (due <= value) { timers.delete(id); callback(); }
    },
  };
}

for (const speed of [1, 4]) {
  test(`range errors on six cameras back off at ${speed}x with fresh evidence after retry`, async () => {
    const h = harness();
    for (let second = 0; second <= 15; second++) {
      if (second === 7) h.recover();
      h.time(second * 1000, second * speed * 1000);
      await flush();
      if (second === 1) assert.equal(h.env.rangeCoverageRef.current, null);
    }
    assert.deepEqual(h.attempts.map(([t]) => t), [0, 2000, 6000, 14000]);
    assert.ok(h.attempts.every(([, url]) => url.startsWith("/chronology/ranges?camera_ids=1,2,3,4,5,6")));
    assert.deepEqual(h.env.rangeCoverageRef.current, { finalized: true });
  });
}

test("paused playback retries once due; changing zoom bypasses the old failed window", async () => {
  const h = harness();
  h.tick(); await flush();
  h.time(1900, null); await flush();
  assert.equal(h.attempts.length, 1);
  h.time(2000, null); await flush();
  assert.equal(h.attempts.length, 2);
  h.env.rangesZoomKey = "1h"; h.tick(); await flush();
  assert.equal(h.attempts.length, 3);
});

test("six short seeks reuse verified ranges; a larger seek requests only the uncovered edge", async () => {
  const h = harness();
  h.recover();
  h.tick(); await flush();
  for (let seek = 1; seek <= 6; seek++) {
    h.time(seek * 1000, seek * 10_000); await flush();
  }
  assert.equal(h.attempts.length, 1);
  h.time(9000, 16 * 60_000); await flush();
  assert.equal(h.attempts.length, 2);
  const query = index => new URL(h.attempts[index][1], "http://fixture").searchParams;
  assert.equal(query(1).get("from"), query(0).get("to"));
  assert.equal(Date.parse(query(1).get("to")) - Date.parse(query(1).get("from")), 16 * 60_000);
  h.time(60_000, 16 * 60_000); await flush();
  assert.equal(h.attempts.length, 3);
  assert.ok(Date.parse(query(2).get("from")) < Date.parse(query(1).get("from")));
});

test("a hung ranges response has its own deadline and does not permanently retain the slot", async () => {
  const h = harness({ hangFirst: true });
  h.tick(); await flush();
  h.time(10_000, null); await flush();
  assert.equal(h.env.rangesInFlightRef.current, null);
  assert.equal(h.env.rangeCoverageRef.current, null);
  h.recover();
  h.time(12_000, null); await flush();
  assert.deepEqual(h.attempts.map(([time]) => time), [0, 12_000]);
  assert.deepEqual(h.env.rangeCoverageRef.current, { finalized: true });
});
