import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import { fitCameraFrames, frameLayoutSearch, savedFrameRatio, sameFrameLayout } from "../lib/liveAspectLayout.js";
import { effectiveFrameRatio } from "../lib/frameAspectRatio.js";

const size = { width: 1466, height: 1232 };
const camera = (id, width = 1920, height = 1080) => ({ id, stream_dimensions: { main: { width: 3840, height: 2160 }, sub: { width, height } } });
const tile = id => ({ id: `view-${id}`, cameraId: String(id), stream: "sub", xPct: 0, yPct: 0, wPct: .3, hPct: .3, z: id });
function check(result, cameras, bounds, toolbarPadding = false) {
  const rectangles = result.map(t => ({ x: t.xPct * bounds.width, y: t.yPct * bounds.height, w: t.wPct * bounds.width, h: t.hPct * bounds.height }));
  rectangles.forEach((r, i) => {
    assert.ok([r.x, r.y, r.w, r.h].every(Number.isFinite));
    assert.ok(r.x >= -.001 && r.y >= -.001 && r.x + r.w <= bounds.width + .001 && r.y + r.h <= bounds.height + .001);
    assert.ok(r.w > 2 && r.h > 36);
    const c = cameras.find(c => String(c.id) === result[i].cameraId);
    const ratio = savedFrameRatio(c, result[i].stream);
    const excess = (r.w - 2) / (r.h - 36) - ratio;
    assert.ok(toolbarPadding ? excess >= -.00001 : Math.abs(excess) < .00001, "the full frame must fit");
    rectangles.slice(i + 1).forEach(b => assert.ok(r.x + r.w <= b.x + .001 || b.x + b.w <= r.x + .001 || r.y + r.h <= b.y + .001 || b.y + b.h <= r.y + .001, "overlapping tiles"));
  });
  return rectangles.reduce((sum, r) => sum + (r.w - 2) * (r.h - 36), 0);
}

test("saved dimensions distinguish Main/Sub and lenses without waiting for video", () => {
  const c = camera(1, 640, 480);
  assert.equal(savedFrameRatio(c, "main"), 16 / 9);
  assert.equal(savedFrameRatio(c, "sub"), 4 / 3);
  assert.equal(savedFrameRatio(camera(2, 4096, 1024), "sub"), 4);
  for (const stream_dimensions of [{}, {sub:{width:0,height:0}}, {sub:{width:Infinity,height:1}}])
    assert.equal(savedFrameRatio({stream_dimensions}, "sub"), 16 / 9);
});

test("measured dimensions are applied only to the matching camera and stream", () => {
  const c = camera(1, 640, 480), view = tile(1);
  const measured = { cameraId: "1", stream: "sub", width: 1080, height: 1920 };
  assert.equal(effectiveFrameRatio(view, c, measured), 9 / 16);
  assert.equal(effectiveFrameRatio(view, c, { ...measured, cameraId: "2" }), 4 / 3);
  assert.equal(effectiveFrameRatio(view, c, { ...measured, stream: "main" }), 4 / 3);
  assert.equal(effectiveFrameRatio(view, c, { ...measured, height: 0 }), 4 / 3);
  assert.equal(effectiveFrameRatio({ ...view, stream: "main" }, c, measured), 16 / 9);
  assert.equal(effectiveFrameRatio(view, null, null), 16 / 9);
});

test("four cameras keep full frames while five no longer collapse into five narrow strips", () => {
  for (const n of [4, 5]) {
    const cameras = Array.from({length:n}, (_, i) => camera(i+1)), tiles = cameras.map(c=>tile(c.id));
    const result = fitCameraFrames(tiles, cameras, size);
    const area = check(result, cameras, size);
    if (n === 5) {
      const oldFrameH = size.height / n - 36;
      assert.ok(area > n * oldFrameH * oldFrameH * (16 / 9) * 2);
      assert.ok(result.some(t=>t.wPct < .9));
    }
    assert.equal(result.length, n);
  }
});

test("mixed panoramic, portrait, square and standard frames stay uncropped and do not overlap", () => {
  const cameras = [camera(1,4096,1024), camera(2,1080,1920), camera(3,640,480), camera(4,1080,1080), camera(5)];
  const tiles = cameras.map(c=>tile(c.id));
  for (const bounds of [size, {width:1600,height:900}, {width:390,height:844}]) {
    check(fitCameraFrames(tiles, cameras, bounds), cameras, bounds);
  }
});

test("a wide camera spans the full bottom row with two standard cameras above in every add order", () => {
  const bounds = { width: 1466, height: 1216 };
  const cameras = [camera(1), { ...camera(2,2048,928), stream_dimensions: {
    main: { width: 4096, height: 1860 }, sub: { width: 2048, height: 928 },
  } }, camera(3)];
  for (const ids of [[1,2,3],[1,3,2],[2,1,3],[2,3,1],[3,1,2],[3,2,1]]) {
    for (const stream of ["main", "sub"]) {
      const views = ids.map(id => ({ ...tile(id), stream }));
      const result = fitCameraFrames(views, cameras, bounds, { minimumWidth: 220 });
      const panorama = result.find(t => t.cameraId === "2");
      assert.deepEqual(result.map(t=>t.id), views.map(t=>t.id));
      assert.ok(panorama.wPct > .999 && panorama.xPct < .001);
      assert.ok(result.filter(t=>t!==panorama).every(t=>t.wPct > .49 && t.yPct+t.hPct < panorama.yPct));
      assert.ok(check(result, cameras, bounds) > bounds.width * bounds.height * .85);
    }
  }
});

test("decoded video corrects stale or missing sizes only for that tile, camera and stream role", () => {
  const fallback = fitCameraFrames([tile(1)], [camera(1)], size);
  const wide = { ...camera(1), stream_dimensions: { sub: { width: 2048, height: 928 } } };
  const measured = { cameraId: "1", stream: "sub", width: 2048, height: 928 };
  const fit = (frame, key = "view-1") => fitCameraFrames([tile(1)], [camera(1)], size,
    { measuredFrames: new Map([[key, frame]]) });
  assert.ok(!sameFrameLayout(fallback, fit(measured)));
  check(fit(measured), [wide], size);
  assert.ok(sameFrameLayout(fallback, fit({ ...measured, stream: "main" })));
  assert.ok(sameFrameLayout(fallback, fit({ ...measured, cameraId: "2" })));
  assert.ok(sameFrameLayout(fallback, fit({ ...measured, height: 0 })));
  assert.ok(sameFrameLayout(fallback, fit(measured, "view-2")));
});

test("substantially larger smallest views win over one giant frame", () => {
  const bounds = {width:1466,height:1216};
  for (const n of [4,5]) {
    const cameras = Array.from({length:n},(_,i)=>i===n-2 ? camera(i+1,2048,928) : camera(i+1));
    const views = cameras.map(c=>tile(c.id));
    const result = fitCameraFrames(views,cameras,bounds,{minimumWidth:220});
    check(result,cameras,bounds);
    const widths = result.map(t=>t.wPct*bounds.width);
    assert.ok(Math.min(...widths) > bounds.width * .40);
    assert.ok(Math.max(...widths) < bounds.width * .60);
  }
});

test("appearance is driven by shapes rather than camera names or input order", () => {
  const cameras=[camera(1,4096,1024),camera(2,1080,1920),camera(3),camera(4,1080,1080),camera(5)];
  const views=cameras.map(c=>tile(c.id));
  const renamed=cameras.map((c,i)=>({...c,name:"Renamed "+i})).reverse();
  const normalize = result => result.map(t=>[t.xPct,t.yPct,t.wPct,t.hPct].map(v=>v.toFixed(6)).join(":")).sort();
  // Isolate geometry from the optional tie-break for an existing arrangement.
  const inputs=views.map(({id,cameraId,stream})=>({id,cameraId,stream}));
  for (const bounds of [size,{width:1160,height:800},{width:900,height:840},{width:390,height:844}]) {
    const result=fitCameraFrames(inputs,cameras,bounds);
    assert.deepEqual(normalize(result),normalize(fitCameraFrames(inputs.slice().reverse(),renamed,bounds)));
    check(result,cameras,bounds);
  }
});

test("configuration changes recalculate deterministically, without mutating or replacing views", () => {
  const cameras = [camera(1),camera(2),camera(3)], tiles = cameras.map(c=>tile(c.id));
  const original = JSON.stringify(tiles), result = fitCameraFrames(tiles,cameras,size);
  assert.equal(JSON.stringify(tiles), original);
  assert.ok(sameFrameLayout(result,fitCameraFrames(result,cameras,size)));
  assert.ok(!sameFrameLayout(result,fitCameraFrames(result,cameras,{width:1600,height:700})));
  result.forEach((t,i)=> {assert.equal(t.id,tiles[i].id); assert.equal(t.stream,tiles[i].stream); assert.equal(t.z,tiles[i].z);});
  assert.equal(fitCameraFrames([],[],size).length,0);
  assert.equal(fitCameraFrames(tiles,cameras,{width:0,height:0}),tiles);
});

test("warm starts for 1 to 64 views fit but are not certified results", () => {
  const start = performance.now();
  for (const n of [1,2,3,6,7,8,12,16,32,64]) {
    const cameras=Array.from({length:n},(_,i)=>camera(i+1, i%3===0?640:1920,i%3===0?480:1080));
    const tiles=cameras.map(c=>tile(c.id));
    const bounds = {width:1600,height:900};
    const search = frameLayoutSearch(tiles,cameras,bounds);
    const draft = search.next().value;
    assert.equal(draft.status, "preview");
    assert.equal(draft.referenceComplete, false);
    check(draft.tiles, cameras, bounds);
    search.return();
  }
  assert.ok(performance.now()-start<4000,"grid construction must be bounded");
});

test("narrow five-camera view leaves toolbar width without cropping or covering neighbours", () => {
  const cameras=Array.from({length:5},(_,i)=>camera(i+1,i===2?2048:1920,i===2?928:1080));
  const tiles=cameras.map(c=>tile(c.id)), bounds={width:357,height:718};
  const padded=fitCameraFrames(tiles,cameras,bounds,{minimumWidth:220});
  check(padded,cameras,bounds,true);
  padded.forEach(tile=> {
    assert.ok(tile.wPct*bounds.width>=219.99);
    assert.ok(tile.xPct>=0&&tile.xPct+tile.wPct<=1.000001);
  });
  assert.ok(sameFrameLayout(padded,fitCameraFrames(padded,cameras,bounds,{minimumWidth:220})));
});

test("Add all requests the equal grid; frame fitting and manual editing remain separate", () => {
  const live=fs.readFileSync(new URL("../app/live/page.js",import.meta.url),"utf8");
  assert.match(live,/data-workspace-align-button="frames"/);
  assert.match(live,/data-workspace-align-button="grid-2x2"/);
  assert.match(live,/function autoLayoutTiles\(\) \{\s*workspaceLayout\.grid\(\)/);
  assert.match(live,/function addAllCameras\(\) \{[\s\S]*?workspaceLayout\.add\([\s\S]*?\{ all: true \}/);
  assert.match(live,/const frameLayoutKey = JSON.stringify/);
  const hook = fs.readFileSync(new URL("../lib/useWorkspaceFrameLayout.js",import.meta.url),"utf8");
  assert.match(hook,/new ResizeObserver\(\(\) => queue\(80\)\)/);
  const controller = fs.readFileSync(new URL("../lib/workspaceLayoutController.js",import.meta.url),"utf8");
  assert.match(controller,/if \(result\?\.referenceComplete && latest\?\.key === request\.key/);
  assert.match(live,/FRAME_ATTRIBUTES = \["data-live-frame-size"\]/);
  assert.match(live,/preferredMinimumWidth: MIN_TILE_W/);
  const player=fs.readFileSync(new URL("../components/TilePlayer.js",import.meta.url),"utf8");
  assert.match(player,/if \(video\.videoWidth && video\.videoHeight\)/);
  assert.match(player,/const ownFrame = decodedFrame\?\.key === frameStreamKey \? decodedFrame : null/);
  assert.match(player,/data-live-frame-size=\{ownFrame\?\.size \|\| ""\}/);
  assert.match(live,/setLayoutMode\("manual"\);\s*updateTile\(dragState/);
});

test("both workspaces supply the persisted footprint minima to the solver", () => {
  for (const file of ["../app/live/page.js", "../app/chronology/page.js"]) {
    const source = fs.readFileSync(new URL(file, import.meta.url), "utf8");
    assert.match(source, /minimumWidth: 0\.05 \* bounds\.width, minimumHeight: 0\.05 \* bounds\.height/);
  }
  const cameras = [1, 2, 3].map(i => camera(i, 9, 16));
  const bounds = { width: 2230, height: 210 };
  const tiles = fitCameraFrames(cameras.map(c => tile(c.id)), cameras, bounds,
    { minimumWidth: bounds.width * .05, minimumHeight: bounds.height * .05 });
  assert.ok(tiles.every(t => t.wPct >= .05 - 1e-12 && t.hPct >= .05 - 1e-12));
  check(tiles, cameras, bounds, true);
});
