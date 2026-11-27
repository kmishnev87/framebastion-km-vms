import assert from "node:assert/strict";
import test from "node:test";
import { solveFrameLayout, frameTradeAllowed } from "../lib/liveAspectLayout.js";
import { makeFrameRequest } from "../lib/frameLayoutClient.js";
import { normalizeFramePriorityCameraId } from "../lib/workspaceLayoutCore.js";

const boxes = (n, withPrior = true) => Array.from({ length: n }, (_, i) => ({
  id: "view-" + i, cameraId: String(101 + i), stream: "sub",
  ...(withPrior ? { xPct: (i % 3) * .31, yPct: i > 2 ? .46 : .05, wPct: .25, hPct: .25 } : {}),
}));
const sorted = (result, key) => result.frames.map(f => f[key]).sort((a, b) => a - b);
const close = (a, b) => assert.ok(Math.abs(a - b) <= 1e-8 * Math.max(1, Math.abs(b)), `${a} != ${b}`);
function sameAreas(a, b) {
  close(a.area, b.area);
  for (const key of ["videoArea", "referenceArea"]) sorted(a, key).forEach((v, i) => close(v, sorted(b, key)[i]));
  assert.ok(frameTradeAllowed(Math.min(...a.frames.map(f => f.ratio)), Math.max(...a.frames.map(f => f.ratio))));
}

for (const [n, width, height, big] of [[3, 1800, 720, 1], [5, 1600, 900, 2]]) {
  test(`any matching camera can take an existing large slot in the ${n}-camera wall`, () => {
    const input = boxes(n), bounds = { width, height }, base = solveFrameLayout(input, [], bounds);
    const cut = (sorted(base, "videoArea")[0] + sorted(base, "videoArea")[n - 1]) / 2;
    assert.equal(base.frames.filter(f => f.videoArea > cut).length, big);
    for (const preferred of input) {
      const result = solveFrameLayout(input, [], bounds, { framePriorityCameraId: preferred.cameraId });
      assert.equal(result.status, "optimal-numeric");
      assert.ok(result.frames.find(f => f.cameraId === preferred.cameraId).videoArea > cut);
      assert.equal(result.frames.filter(f => f.videoArea > cut).length, big);
      sameAreas(result, base);
    }
  });
}

test("a preferred camera of a different shape cannot take area by breaking the existing rules", () => {
  const views = boxes(2), cameras = [
    { id: views[0].cameraId, stream_dimensions: { sub: { width: 4, height: 1 } } },
    { id: views[1].cameraId, stream_dimensions: { sub: { width: 9, height: 16 } } },
  ];
  const bounds = { width: 1280, height: 800 }, options = { preferredMinimumWidth: 220 };
  const base = solveFrameLayout(views, cameras, bounds, options);
  const result = solveFrameLayout(views, cameras, bounds, { ...options, framePriorityCameraId: views[0].cameraId });
  sameAreas(result, base);
  result.frames.forEach((f, i) => close(f.referenceArea, base.frames[i].referenceArea));
  close(result.frames[0].ratio, .90);
  assert.ok(result.frames[1].ratio >= 1.25);
});

test("only one normalized preference is carried, and changing or clearing it restarts the same geometry", () => {
  const views = boxes(3), bounds = { width: 1800, height: 720 };
  const key = framePriorityCameraId => makeFrameRequest(views, new Map(), bounds, { framePriorityCameraId }).key;
  assert.notEqual(key("101"), key("102"));
  assert.notEqual(key("101"), key(null));
  assert.equal(key("101"), key(101));
  assert.equal(key(null), key(undefined));
  assert.equal(normalizeFramePriorityCameraId(" 101 "), "101");
  assert.equal(normalizeFramePriorityCameraId(["101", "102"]), null);
});
