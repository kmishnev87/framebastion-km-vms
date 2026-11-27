import { test } from "node:test";
import assert from "node:assert/strict";
import { LIVE_BUFFER_HINT_DELAY_MS, watchLiveBuffering } from "../lib/liveBufferingHint.js";

function fixture(withFrameCallback = true) {
  const timers = new Map(), frames = new Map(), history = [];
  let id = 0, hidden = false;
  const video = Object.assign(new EventTarget(), { paused: false, ended: false, error: null,
    currentTime: 2.44, readyState: 2, seeking: false });
  if (withFrameCallback) {
    video.requestVideoFrameCallback = fn => { const key = ++id; frames.set(key, fn); return key; };
    video.cancelVideoFrameCallback = key => frames.delete(key);
  }
  const cleanup = watchLiveBuffering(video, value => history.push(value), {
    schedule(fn, delay) { assert.equal(delay, LIVE_BUFFER_HINT_DELAY_MS); const key = ++id; timers.set(key, fn); return key; },
    cancel(key) { timers.delete(key); }, isHidden: () => hidden,
  });
  return {
    video, timers, frames, history, cleanup, hide: () => { hidden = true; },
    fire: event => video.dispatchEvent(new Event(event)),
    runTimers() { for (const [key, fn] of [...timers]) { timers.delete(key); fn(); } },
    present(time) { for (const [key, fn] of [...frames]) { frames.delete(key); fn(0, { mediaTime: time }); } },
  };
}

test("startup, buffered network warning, and short decoder wait never flash a chip", () => {
  const x = fixture();
  x.fire("waiting");
  assert.equal(x.timers.size, 0);
  x.fire("playing");
  x.video.readyState = 4;
  x.fire("stalled");
  assert.equal(x.timers.size, 0);
  x.video.readyState = 2;
  x.fire("waiting"); x.fire("stalled");
  assert.equal(x.timers.size, 1);
  x.video.readyState = 4;
  x.present(2.47);
  x.runTimers();
  assert.deepEqual(x.history, []);
  assert.equal(x.frames.size, 0);
  x.cleanup();
});

test("a sustained wait clears with a fresh presentation, not just a transport event", () => {
  const x = fixture();
  x.fire("playing"); x.fire("waiting");
  x.runTimers();
  assert.deepEqual(x.history, [true]);
  x.fire("canplay"); x.fire("playing");
  assert.deepEqual(x.history, [true]);
  x.present(2.47); // a queued final MSE frame does not end the wait
  assert.equal(x.frames.size, 1);
  x.video.readyState = 4;
  x.present(2.48);
  assert.deepEqual(x.history, [true, false]);
  x.fire("waiting");
  x.fire("emptied");
  assert.equal(x.timers.size + x.frames.size, 0);
  x.fire("waiting");
  assert.equal(x.timers.size, 0);
  x.cleanup();
});

test("pause, cleanup and a background tab do not leave an independent buffering timer", () => {
  const x = fixture(false);
  x.fire("playing"); x.fire("waiting"); x.runTimers();
  x.fire("pause");
  assert.deepEqual(x.history, [true, false]);
  x.hide(); x.fire("waiting");
  assert.equal(x.timers.size, 0);
  x.cleanup();
  x.fire("playing"); x.fire("waiting");
  assert.equal(x.timers.size, 0);
});

test("without video-frame callbacks, actual time progress clears buffering", () => {
  const x = fixture(false);
  x.fire("playing"); x.fire("waiting"); x.runTimers();
  x.fire("timeupdate");
  assert.deepEqual(x.history, [true]);
  x.video.currentTime = 2.51;
  x.fire("timeupdate");
  assert.deepEqual(x.history, [true, false]);
  x.cleanup();
});
