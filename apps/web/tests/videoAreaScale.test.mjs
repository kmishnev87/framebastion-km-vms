import { test } from "node:test";
import assert from "node:assert/strict";
import { physicalVideoBox, planPhysicalVideoScale, snapVideoTarget, videoFramePlacement, videoSampleFootprint } from "../lib/videoAreaScale.js";

test("the agreed curve is monotone without a seam at 1.25, 2 or 4", () => {
  const anchors = [[1.2, 1], [1.25, 1], [1.375, 1.027777778], [1.5, 1.12962963],
    [1.625, 1.3125], [1.75, 1.555555556], [1.875, 1.810185185], [2, 2], [4, 4], [8, 8]];
  for (const [factor, expected] of anchors) assert.ok(Math.abs(videoSampleFootprint(factor) - expected) < 1e-7);
  let last = 1;
  for (let i = 1000; i <= 10000; i++) {
    const result = videoSampleFootprint(i / 1000);
    assert.ok(result >= last && result - last < 0.0021);
    last = result;
  }
});

test("retina, panoramic and low-resolution inputs use the physical fitted image, not the stream label", () => {
  const before = planPhysicalVideoScale(3840, 2160, 480, 270);
  const retina = planPhysicalVideoScale(3840, 2160, 960, 540);
  assert.equal(before.footprintX, 8);
  assert.equal(retina.footprintX, 4);
  assert.deepEqual(retina.target, { width: 960, height: 540, x: 0, y: 0 });
  assert.equal(planPhysicalVideoScale(1920, 1080, 1920, 1080).filter, false);
  const low = planPhysicalVideoScale(1280, 720, 240, 135);
  assert.equal(low.filter, true);
  assert.equal(low.footprintY, 16 / 3);
  const panorama = planPhysicalVideoScale(3840, 960, 960, 540);
  assert.equal(panorama.footprintX, 4);
  assert.equal(panorama.footprintY, 4);
  assert.deepEqual(panorama.target, { width: 960, height: 240, x: 0, y: 150 });
  assert.equal(planPhysicalVideoScale(3840, 2160, 3200, 1800).warm, true);
  assert.equal(planPhysicalVideoScale(3840, 2160, 3200, 1800).filter, false);
  assert.equal(planPhysicalVideoScale(3840, 2160, 1, 1).supported, false);
});

test("physical observer sizes win over approximation; approximation includes zoom and monitor DPI", () => {
  const element = { ownerDocument: { defaultView: { devicePixelRatio: 2 } },
    getBoundingClientRect: () => ({ width: 480, height: 270 }) };
  assert.deepEqual(physicalVideoBox(element), { width: 960, height: 540 });
  assert.deepEqual(physicalVideoBox(element, { devicePixelContentBoxSize: [{ inlineSize: 961, blockSize: 540 }] }),
    { width: 961, height: 540 });
});

test("DPR wins when Edge's observed device box is unscaled or from a previous display", () => {
  const contentRect = { width: 480.4, height: 270.2 };
  const ratio = { devicePixelRatio: 2 };
  const element = { ownerDocument: { defaultView: ratio } };
  const entry = { contentRect, devicePixelContentBoxSize: [{ inlineSize: 480, blockSize: 270 }] };
  assert.deepEqual(physicalVideoBox(element, entry), { width: 961, height: 540 });
  ratio.devicePixelRatio = 1.5;
  assert.deepEqual(physicalVideoBox(element, entry), { width: 721, height: 405 });
});

test("CSS uses the same integer rectangle as the GPU with both kinds of letterbox", () => {
  for (const [bw, bh, sw, sh] of [[1118, 535, 2560, 1440], [720, 529, 3840, 960], [1579, 834, 1280, 720]]) {
    const plan = planPhysicalVideoScale(sw, sh, bw, bh);
    const snapped = snapVideoTarget(plan);
    const css = videoFramePlacement(plan);
    assert.deepEqual([css.left, css.top, css.width, css.height].map((value, i) =>
      Math.round(parseFloat(value) * [bw,bh,bw,bh][i] / 100)),
    [snapped.x, snapped.y, snapped.width, snapped.height]);
    assert.ok(Number.isInteger(snapped.x) && Number.isInteger(snapped.y));
    assert.ok(snapped.x + snapped.width <= bw && snapped.y + snapped.height <= bh);
  }
  assert.equal(snapVideoTarget(planPhysicalVideoScale(2560, 1440, 1118, 535)).x, 83);
  assert.equal(videoFramePlacement(null), undefined);
});
