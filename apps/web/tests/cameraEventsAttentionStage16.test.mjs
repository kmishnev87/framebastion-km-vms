import test from "node:test";
import assert from "node:assert/strict";
import { cameraIsBeingWatched, enqueueArrivals, silenceWatchedCameraEvent } from "../lib/cameraEventAttention.js";

test("critical cards survive later ordinary messages in either order", () => {
  const fire = {id: 1, kind: "fire"}, motion = {id: 2, kind: "motion"}, other = {id: 3, rule_kind: "tamper"};
  assert.deepEqual(enqueueArrivals([], [motion, fire]), [fire, motion]);
  const queue = enqueueArrivals([], [fire, motion]);
  assert.deepEqual(queue, [fire, motion]);
  assert.deepEqual(enqueueArrivals(queue, [other, motion]), [fire, other, motion]);
});

function scene() {
  const frame = {};
  const player = { getBoundingClientRect: () => ({ left: 20, top: 20, right: 400, bottom: 250 }),
    contains: item => item === frame };
  const doc = { visibilityState: "visible", defaultView: { innerWidth: 1000, innerHeight: 700 },
    querySelectorAll: selector => selector === '[data-render-context="live"][data-live-camera-id="3"]' ? [player] : [],
    elementFromPoint: () => frame };
  return { frame, player, doc };
}

test("only the exact displayed live camera is quiet without requiring a playing video", () => {
  const { doc } = scene();
  assert.equal(cameraIsBeingWatched(3, doc), true);
  assert.equal(cameraIsBeingWatched(4, doc), false);
  assert.equal(cameraIsBeingWatched(null, doc), false);
  assert.equal(cameraIsBeingWatched('3"]', doc), false);
});

test("a hidden tab and another camera's fullscreen never mute alerts", () => {
  const { doc, player } = scene();
  doc.visibilityState = "hidden"; assert.equal(cameraIsBeingWatched(3, doc), false);
  doc.visibilityState = "visible";
  doc.fullscreenElement = { contains: element => element === player }; assert.equal(cameraIsBeingWatched(3, doc), true);
  doc.fullscreenElement = { contains: () => false }; assert.equal(cameraIsBeingWatched(3, doc), false);
});

test("a visible portion of a camera beside a PTZ overlay still counts", () => {
  const { doc, frame } = scene();
  doc.elementFromPoint = (x, y) => x < 200 && y > 150 ? frame : {};
  assert.equal(cameraIsBeingWatched(3, doc), true);
});

test("offscreen or covered players are not treated as watched", () => {
  const { doc, player, frame } = scene();
  doc.elementFromPoint = () => ({}); assert.equal(cameraIsBeingWatched(3, doc), false);
  doc.elementFromPoint = () => null; assert.equal(cameraIsBeingWatched(3, doc), false);
  doc.elementFromPoint = () => frame;
  player.getBoundingClientRect = () => ({ left: -400, top: 0, right: -1, bottom: 100 });
  assert.equal(cameraIsBeingWatched(3, doc), false);
});

test("critical alarms still alert while watching and no history is modified", () => {
  const { doc } = scene();
  const event = { camera_id: 3, kind: "motion", read: false };
  assert.equal(silenceWatchedCameraEvent(event, doc), true);
  assert.deepEqual(event, { camera_id: 3, kind: "motion", read: false });
  for (const kind of ["fire", "tamper"]) assert.equal(silenceWatchedCameraEvent({ ...event, kind }, doc), false);
});
