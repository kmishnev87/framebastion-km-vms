import assert from "node:assert/strict";
import test from "node:test";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import { startCameraOverviewPoll } from "../lib/cameraOverviewPoll.js";

test("camera polling waits for an in-flight refresh instead of invalidating it", async () => {
  let calls = 0, deferred, next, signal, timerCancelled = false;
  const stop = startCameraOverviewPoll(current => {
    signal = current;
    calls += 1;
    return new Promise(resolve => { deferred = resolve; });
  }, {
    schedule(fn, delay) { assert.equal(delay, 5000); next = fn; return 1; },
    cancel() { timerCancelled = true; },
  });
  assert.equal(calls, 1);
  assert.equal(next, undefined);
  deferred();
  await Promise.resolve();
  assert.equal(calls, 1);
  const refresh = next();
  assert.equal(calls, 2);
  stop();
  deferred();
  await refresh;
  assert.equal(signal.aborted, true);
  assert.equal(timerCancelled, true);
});

test("camera badge does not confuse an unrelated archive error with its recording", () => {
  const page = readFileSync(new URL("../app/cameras/page.js", import.meta.url), "utf8");
  const badge = page.slice(page.indexOf("function getCameraRuntimeBadge("), page.indexOf("export default function CamerasPage("));
  const getBadge = vm.runInNewContext(`${badge}; getCameraRuntimeBadge`, { normalizeRuntimeError: value => value });
  const copy = { error: "error", recordingNow: "recording", recordingWaiting: "waiting", disabled: "disabled" };
  const camera = { enabled: true };
  const health = { last_error: "other camera's storage is unavailable" };
  assert.equal(getBadge(camera, { confirmed_recording: true, job_state: "recording" }, health, copy).text, "recording");
  assert.equal(getBadge(camera, { job_state: "idle", stale_error_ignored: true, last_error: "old error" }, health, copy).text, "waiting");
  assert.equal(getBadge(camera, { job_state: "error", current_failure: true }, health, copy).text, "error");
  assert.equal(getBadge({ enabled: false }, { confirmed_recording: true }, health, copy).text, "disabled");
});

test("the Cameras tab does not poll in the background and immediately catches up on return", async () => {
  const visibility = new EventTarget();
  visibility.hidden = true;
  let scans = 0;
  let scheduleCount = 0;
  let cancels = 0;
  const stop = startCameraOverviewPoll(async () => { scans += 1; }, {
    visibility, schedule: () => ++scheduleCount, cancel: () => { cancels += 1; },
  });
  assert.equal(scans, 0);
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  await Promise.resolve();
  assert.equal(scans, 1);
  assert.equal(scheduleCount, 1);
  visibility.hidden = true;
  visibility.dispatchEvent(new Event("visibilitychange"));
  assert.equal(cancels, 1);
  visibility.hidden = false;
  visibility.dispatchEvent(new Event("visibilitychange"));
  await Promise.resolve();
  assert.equal(scans, 2);
  stop();
});
