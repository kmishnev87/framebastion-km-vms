import assert from "node:assert/strict";
import test from "node:test";
import { frameTradeAllowed, frameLayoutSearch, solveFrameLayout } from "../lib/liveAspectLayout.js";

test("hard outer bounds are never relaxed; an explicitly preferred width may be", () => {
  const tiles = [1, 2].map(i => ({ id: String(i), cameraId: String(i) }));
  const bounds = { width: 430, height: 60 };
  assert.equal(solveFrameLayout(tiles, [], bounds, { minimumWidth: 220 }).status, "infeasible");
  const fitted = solveFrameLayout(tiles, [], bounds, { preferredMinimumWidth: 220, minimumWidth: 25 });
  assert.equal(fitted.status, "optimal-numeric");
  assert.ok(fitted.tiles.every(tile => tile.wPct * bounds.width >= 25 - 1e-10));
  const tall = solveFrameLayout(tiles, [], { width: 406, height: 109 }, { minimumHeight: 60, minimumWidth: 201 });
  assert.equal(tall.status, "infeasible");
  const constrained = solveFrameLayout(tiles, [], { width: 430, height: 112 }, { minimumHeight: 88, minimumWidth: 202 });
  assert.equal(constrained.status, "optimal-numeric");
  assert.ok(constrained.tiles.every(tile => tile.wPct * 430 >= 202 - 1e-10 && tile.hPct * 112 >= 88 - 1e-10));
});

const header = 34, border = 1, gap = 6, minToolbar = 220;
const heightExtra = header + 2 * border;
const tolerance = 1e-7; // Only for floating-point comparisons in the independent oracle.

function lexCompare(a, b) {
  for (let i = 0; i < a.length; i++) {
    if (Math.abs(a[i] - b[i]) > tolerance) return Math.sign(a[i] - b[i]);
  }
  return 0;
}

// Two rectangles must be horizontally separated or vertically separated.
// For each orientation the remaining feasible sizes form a clipped rectangle
// in s1, s2, where s = sqrt(video area). This oracle does not call the product.
function twoCameraReference(width, height, formats) {
  const roots = formats.map(([w, h]) => Math.sqrt(w / h));
  const caps = roots.map(k => Math.min((width - 2 * border) / k, (height - heightExtra) * k));
  const branches = [
    { factors: roots, budget: width - 4 * border - gap },
    { factors: roots.map(k => 1 / k), budget: height - 2 * heightExtra - gap }
  ];
  const rank = sizes => [...sizes.slice().sort((a, b) => a - b), ...sizes];
  let reference = null;
  for (const { factors: a, budget } of branches) {
    const smallest = Math.min(...caps, budget / (a[0] + a[1]));
    if (smallest <= 0) continue;
    for (const i of [0, 1]) {
      const other = 1 - i;
      const sizes = [smallest, smallest];
      sizes[i] = Math.min(caps[i], (budget - a[other] * smallest) / a[i]);
      if (!reference || lexCompare(rank(sizes), rank(reference)) > 0) reference = sizes;
    }
  }
  assert.ok(reference);
  const area = sizes => sizes[0] ** 2 + sizes[1] ** 2;
  let best = reference;
  for (const winner of [-1, 0, 1]) {
    const lower = reference.map((s, i) => {
      if (winner === -1) return s;
      return s * Math.sqrt(winner === i ? 1.25 : 0.90);
    });
    for (const { factors: a, budget } of branches) {
      const vertices = [];
      for (const x of [lower[0], caps[0]]) {
        for (const y of [lower[1], caps[1]]) vertices.push([x, y]);
        vertices.push([x, (budget - a[0] * x) / a[1]]);
      }
      for (const y of [lower[1], caps[1]]) vertices.push([(budget - a[1] * y) / a[0], y]);
      for (const sizes of vertices) {
        if (sizes.some((s, i) => s < lower[i] - tolerance || s > caps[i] + tolerance)) continue;
        if (a[0] * sizes[0] + a[1] * sizes[1] > budget + tolerance) continue;
        if (area(sizes) > area(best) + tolerance) best = sizes;
      }
    }
  }
  // The free optimum and its reference are both feasible with the Live toolbar.
  for (const sizes of [reference, best]) {
    assert.ok(sizes.every((s, i) => s * roots[i] + 2 * border >= minToolbar - tolerance));
  }
  return { baseAreas: reference.map(s => s * s), optimalArea: area(best) };
}


function solve(width, height, ratios, options = {}) {
  const tiles = ratios.map((_, i) => ({ id: "v" + i, cameraId: String(i), stream: "main" }));
  const cameras = ratios.map((r, i) => ({ id: i, stream_dimensions: { main: {width: r, height: 1} } }));
  return solveFrameLayout(tiles, cameras, { width, height }, { minimumWidth: minToolbar, ...options });
}

const close = (a, b, tolerance = 1e-7) => assert.ok(
  Math.abs(a-b) <= tolerance * Math.max(1, Math.abs(b)), `${a} differs from ${b}`);

function checkPolicy(report) {
  assert.equal(report.status, "optimal-numeric");
  assert.ok(report.referenceComplete);
  close(report.area, report.upperArea);
  const q = report.frames.map(f => f.ratio);
  assert.ok(Math.min(...q) >= .90 - 1e-12);
  if (Math.min(...q) < 1 - 1e-12) {
    assert.ok(Math.max(...q) >= 1.25 - 1e-12);
    assert.ok(report.area > report.frames.reduce((sum, f) => sum + f.referenceArea, 0));
  }
}

test("matched independently solved reference and optimal area on 189 two-camera walls", () => {
  const sizes = [[1280,800],[1280,720],[1600,900],[1920,1080],[1800,720],[1024,768],[900,900],[768,1024],[720,1280]];
  const formats = [[16,9],[4,3],[1,1],[9,16],[21,9],[4,1]];
  let count = 0;
  for (const [w, h] of sizes) for (let i = 0; i < formats.length; i++) {
    for (let j = i; j < formats.length; j++) {
      const pair = [formats[i], formats[j]];
      const oracle = twoCameraReference(w,h,pair);
      const report = solve(w,h,pair.map(([width,height]) => width / height));
      checkPolicy(report);
      report.frames.forEach((f,k) => close(f.referenceArea,oracle.baseAreas[k]));
      close(report.area,oracle.optimalArea);
      count++;
    }
  }
  assert.equal(count,189);
});

test("the reported 1.0.9 regressions", () => {
  const three = solve(1800,720,[16/9,16/9,16/9]);
  checkPolicy(three);
  close(three.coverage, .9244787808641975);
  assert.ok(Math.max(...three.frames.map(f => f.ratio)) > 4.19);
  const mixed = solve(1600,900,[16/9,9/16]);
  close(mixed.coverage, .7677);
  mixed.frames.forEach(f => close(f.ratio,1));
  const pan = solve(1280,800,[4,9/16]);
  close(pan.frames[0].ratio,.90);
  close(pan.frames[1].ratio,1.2924155047899535);
});

test("zero area, insufficient vertical chrome and a hidden workspace have explicit outcomes", () => {
  const t = [{id: "v", cameraId: "1"}], run = (width,height,options) =>
    solveFrameLayout(t,[],{width,height},options);
  assert.equal(solveFrameLayout([],[],{width:100,height:100}).status,"empty");
  assert.equal(run(0,500).status,"hidden");
  assert.equal(run(500,36).status,"infeasible");
  assert.equal(run(1,500).status,"infeasible");
  const thin = run(100,37);
  checkPolicy(thin);
  close(thin.frames[0].videoArea,16/9);
  const compact = solve(150,80,[1,1],{minimumWidth:120});
  checkPolicy(compact);
  // Two full-width toolbars can stack if space permits. At height 77 they cannot.
  const smaller = solve(150,77,[1,1],{minimumWidth:0,preferredMinimumWidth:120});
  checkPolicy(smaller);
  assert.ok(smaller.tiles.every(t => t.wPct*150 < 120));
});

test("a draft has no reference; each later published trade meets the current reference", () => {
  const tiles = ["a","b","c"].map(id => ({id,cameraId:id}));
  const job = frameLayoutSearch(tiles,[],{width:1800,height:720});
  const draft = job.next().value;
  assert.equal(draft.status,"preview");
  assert.ok(draft.frames.every(f => f.referenceArea === null && f.ratio === null));
  let published = 0, step;
  do {
    step = job.next();
    if (step.value?.status === "preview") continue;
    if (step.value) {
      assert.ok(step.value.referenceComplete);
      assert.ok(step.value.frames.every(f => f.ratio >= .9-1e-12));
      published++;
    }
  } while (!step.done);
  assert.ok(published >= 2);
  checkPolicy(step.value);
});

test("dense mixed starting geometry improves the minimum full frame without certifying a trade", () => {
  const formats = [16/9,4/3,1,9/16,21/9,4,16/9,3/2,5/4,4/3,16/9,3/4,2.35,5/3,4,16/9];
  const tiles = formats.map((ratio, i) => ({ id: "t"+i, cameraId: "c"+i, stream: "main" }));
  const cameras = formats.map((ratio, i) => ({ id: "c"+i, stream_dimensions: { main: { width: ratio, height: 1 } } }));
  const bounds = { width: 1920, height: 1080 };
  const search = frameLayoutSearch(tiles, cameras, bounds, { minimumWidth: minToolbar });
  const first = search.next().value;
  let draft;
  for (let step = 0; step < 1500 && !draft; step++) draft = search.next().value;
  search.return();
  assert.equal(first.status, "preview");
  assert.equal(draft?.status, "preview");
  assert.equal(draft.referenceComplete, false);
  assert.ok(draft.coverage > .73);
  assert.ok(draft.frames.every(f => f.referenceArea === null && f.ratio === null));
  const rects = draft.tiles.map(t => ({
    x: bounds.width*t.xPct, y: bounds.height*t.yPct,
    w: bounds.width*t.wPct, h: bounds.height*t.hPct
  }));
  rects.forEach((r,i) => {
    assert.ok(r.x >= -tolerance && r.y >= -tolerance && r.x+r.w <= bounds.width+tolerance && r.y+r.h <= bounds.height+tolerance);
    assert.ok(r.w >= minToolbar-tolerance);
    close((r.w-2*border)/(r.h-heightExtra), formats[i]);
    rects.slice(0,i).forEach(b => assert.ok(r.x+r.w+gap <= b.x+tolerance || b.x+b.w+gap <= r.x+tolerance
      || r.y+r.h+gap <= b.y+tolerance || b.y+b.h+gap <= r.y+tolerance));
  });
});

test("the dense bit mask boundary preserves a certified layout across its last tile", () => {
  for (const count of [16,17]) {
    const formats = Array.from({length:count}, (_,i) => i % 2 ? 16/9 : 4/3);
    const report = solve(count*minToolbar+(count-1)*gap, 80, formats, { minimumHeight: 80 });
    checkPolicy(report);
    assert.equal(report.tiles.length, count);
    report.frames.forEach((f,i) => close(f.referenceArea, formats[i]*(80-heightExtra)**2));
    report.tiles.forEach(t => close(t.wPct*(count*minToolbar+(count-1)*gap), minToolbar));
  }
});

test("dense reference keeps camera identities and placement with repeated proportions and priority", () => {
  const formats = [16/9, 4/3, 1, 9/16, 21/9, 4, 16/9, 3/2];
  const tiles = formats.map((_, i) => ({
    id: "t" + i, cameraId: "c" + i, stream: "main",
    xPct: (i % 4) * .24, yPct: Math.floor(i / 4) * .45, wPct: .23, hPct: .42,
  }));
  const cameras = formats.map((width, i) => ({
    id: "c" + i, stream_dimensions: { main: { width, height: 1 } },
  }));
  // Captured from the exact search before optimizing its numeric hot path.
  const placement = [
    [0, 0, .315961290, .348252957],
    [.723118879, .313773272, .276881121, .401119272],
    [.183329648, .353808512, .239925641, .458015955],
    [0, .353808512, .180204648, .599576829],
    [.638172580, 0, .361827420, .308217717],
    [.426380289, .739449310, .512280719, .260550690],
    [.319086290, 0, .315961290, .348252957],
    [.426380289, .353808512, .293613590, .380085242],
  ];
  const areas = [205647.9721, 210366.4562, 210366.4562, 210366.4562, 205647.9721, 240874.3239, 205647.9721, 210366.4562];
  const search = frameLayoutSearch(tiles, cameras, { width: 1920, height: 1080 }, {
    minimumWidth: minToolbar, framePriorityCameraId: "c6",
  });
  let report;
  for (let step = 0; step < 100_000; step++) {
    const next = search.next();
    if (next.value?.referenceComplete) { report = next.value; break; }
    if (next.done) break;
  }
  search.return();
  assert.ok(report?.referenceComplete, "search must deliver a certified reference");
  assert.equal(report.tiles.length, tiles.length);
  report.tiles.forEach((tile, i) => {
    assert.equal(tile.id, tiles[i].id);
    assert.equal(tile.cameraId, tiles[i].cameraId);
    [tile.xPct, tile.yPct, tile.wPct, tile.hPct].forEach((value, j) => close(value, placement[i][j]));
    const frame = report.frames[i];
    assert.equal(frame.cameraId, tiles[i].cameraId);
    close(frame.referenceArea, areas[i], 1e-8);
    close(frame.videoArea, areas[i], 1e-8);
  });
});

test("closed retention and gain thresholds are checked before display rounding", () => {
  assert.ok(frameTradeAllowed(.9,1.25));
  assert.ok(!frameTradeAllowed(.89999999,1.8));
  assert.ok(!frameTradeAllowed(.9,1.24999999));
  assert.ok(frameTradeAllowed(1,1));
});

test("positive extreme stream ratios do not silently revert to 16:9", () => {
  for (const ratio of [100,.01]) {
    const result = solve(3000,1500,[ratio],{minimumWidth:0});
    const t = result.tiles[0];
    close((3000*t.wPct-2)/(1500*t.hPct-36),ratio);
  }
});
