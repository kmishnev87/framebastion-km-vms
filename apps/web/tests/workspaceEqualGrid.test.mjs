import assert from "node:assert/strict";
import test from "node:test";
import { fitWorkspaceGrid, isWorkspaceGridMode, layoutWorkspaceGrid, normalizeWorkspaceLayoutMode, workspaceGridColumns, workspaceGridSlots, MAX_WORKSPACE_CAMERAS } from "../lib/workspaceEqualGrid.js";
import { createWorkspaceFrameAttempt, createWorkspaceLayoutController } from "../lib/workspaceLayoutController.js";
import { makeFrameRequest, mergeFrameGeometry } from "../lib/frameLayoutClient.js";

const tiles = (n, start = 1) => Array.from({ length: n }, (_, i) => ({
  id: "view" + (start + i), cameraId: String(start + i), stream: "sub", xPct: .1, yPct: .1, wPct: .1, hPct: .1,
}));
const wide = { width: 1920, height: 1080 };
const square = { width: 870, height: 870 };
const eps = 1e-7;

test("one cell initially and then pairs, with exactly ten cells in a short 4+4+2 row layout", () => {
  assert.deepEqual(tiles(16, 0).map((_,i) => workspaceGridSlots(i + 1)), [1,2,4,4,6,6,8,8,10,10,12,12,14,14,16,16]);
  const ten = fitWorkspaceGrid(10, wide);
  assert.deepEqual([ten.cols, ten.rows, ten.slots], [4, 3, 10]);
  const output = layoutWorkspaceGrid(tiles(10), wide);
  assert.ok(output[8].xPct > output[0].xPct);
  assert.equal(output[8].wPct, output[0].wPct);
  assert.equal(output.length, 10);
});

test("both fullscreen width and compact windows maximize a common uncropped video aperture", () => {
  assert.equal(fitWorkspaceGrid(5, wide).cols, 3);
  assert.equal(fitWorkspaceGrid(5, square).cols, 2);
  for (const box of [wide, square, { width: 412, height: 278 }, { width: 984, height: 167 }, { width: 23, height: 19 }]) {
    for (let n = 1; n <= MAX_WORKSPACE_CAMERAS; n++) {
      const input = tiles(n);
      const output = layoutWorkspaceGrid(input, box);
      const fit = fitWorkspaceGrid(n, box);
      assert.deepEqual(output.map(t=>[t.id,t.stream]), input.map(t=>[t.id,t.stream]));
      if (fit.gap && fit.w > .05 * box.width + eps && fit.h > .05 * box.height + eps) {
        assert.ok(Math.abs((fit.w - 2) / (fit.h - 36) - 16/9) < eps);
      }
      for (let i = 0; i < n; i++) {
        const a = output[i];
        assert.ok(a.xPct >= 0 && a.yPct >= 0 && a.xPct+a.wPct <= 1+eps && a.yPct+a.hPct <= 1+eps);
        assert.ok(a.wPct >= .05-eps && a.hPct >= .05-eps);
        for (const b of output.slice(0,i)) assert.ok(a.xPct+a.wPct <= b.xPct+eps || b.xPct+b.wPct <= a.xPct+eps ||
          a.yPct+a.hPct <= b.yPct+eps || b.yPct+b.hPct <= a.yPct+eps);
      }
    }
  }
});

function fixture(mode, n, cameras = new Map()) {
  let state = { ready: true, mode, tiles: tiles(n), bounds: wide };
  let choice = null, reply, requests = 0;
  const notices = [];
  const controller = createWorkspaceLayoutController({
    read: () => ({ ...state, visible: state.tiles, measure: () => ({bounds:state.bounds, options:{}}),
      request: selected => makeFrameRequest(selected, cameras, state.bounds, {}) }),
    commit: (mode, additions, placed, done) => {
      const all = mergeFrameGeometry([...state.tiles, ...additions], placed);
      state = { ...state, mode, tiles: all };
      done?.();
    },
    notify: notice => notices.push(notice), showChoice: value => { choice = value; },
    attempt: { start: (request, done) => { requests++; reply = {request,done}; }, cancel() {}, dispose() {} },
  });
  return { controller, notices, read: () => state, choice: () => choice, requests: () => requests, reply: () => reply,
    resize: bounds => {state={...state,bounds}; controller.sync();},
    switchStream: (cameraId, stream, sync = true) => {
      state = {...state, tiles: state.tiles.map(tile => tile.cameraId === cameraId ? {...tile, stream} : tile)};
      if (sync) controller.sync();
    },
    remove: () => {controller.cancel(); state={...state,tiles:state.tiles.slice(0,-1)}; controller.sync();} };
}

test("bulk add respects the sixteen-view boundary while the rest of the camera catalog stays available", () => {
  const h = fixture("manual", 0), catalog = tiles(50);
  h.controller.add(catalog, { all: true });
  assert.equal(h.read().mode, "grid");
  assert.equal(h.read().tiles.length, 16);
  assert.equal(catalog.length, 50);
  assert.equal(h.requests(), 0);
  assert.equal(h.controller.add([catalog[16]]), false);
  assert.deepEqual(h.notices, ["limit","limit"]);
  h.remove();
  h.controller.add([catalog[16]]);
  assert.equal(h.read().tiles.at(-1).cameraId, "17");
  assert.equal(h.read().mode, "grid");
  assert.equal(h.requests(), 0);
});

test("fixed columns preserve order, selection and mode on add, remove and resize without a frame search", () => {
  for (const columns of [2, 3]) {
    const mode = `grid-${columns}`;
    assert.equal(normalizeWorkspaceLayoutMode(mode), mode);
    assert.equal(isWorkspaceGridMode(mode), true);
    assert.equal(workspaceGridColumns(mode), columns);
    const h = fixture("grid", 6);
    const before = h.read().tiles;
    h.controller.grid(mode);
    h.resize(square);
    assert.deepEqual(h.read().tiles, before);
    h.controller.add(tiles(21), { all: true });
    assert.equal(h.read().tiles.length, 16);
    h.remove();
    assert.equal(h.read().mode, mode);
    assert.deepEqual(h.read().tiles.map(t => t.cameraId), tiles(15).map(t => t.cameraId));
    assert.equal(h.requests(), 0);
    h.controller.frames();
    h.reply().done(null, "timeout");
    assert.equal(h.read().mode, mode);
    h.controller.grid();
    assert.equal(h.read().mode, "grid");
    assert.notDeepEqual(h.read().tiles.slice(0, 6), before);
  }
});

test("seventh camera is provisional until frame success or explicit confirmation", () => {
  const h = fixture("frames",6); const before = h.read().tiles;
  let cancelled = 0, committed = 0;
  const add = () => h.controller.add(tiles(1,7), { cancelled:()=>cancelled++, done:()=>committed++ });
  add();
  assert.equal(h.read().tiles, before);
  assert.equal(h.reply().request.tiles.length, 7);
  h.reply().done(null, "timeout");
  assert.equal(h.choice().count, 7);
  h.controller.dismiss();
  assert.equal(cancelled,1); assert.equal(committed,0); assert.equal(h.read().tiles,before);
  add(); h.reply().done(null,"timeout"); h.choice().accept();
  assert.equal(committed,1); assert.equal(h.read().tiles.length,7); assert.equal(h.read().mode,"grid");
});

test("frame success applies checked geometry while resize keeps grid mode and never starts a worker", () => {
  const h = fixture("frames",6);
  h.controller.add(tiles(1,7));
  h.reply().done({referenceComplete:true,tiles:layoutWorkspaceGrid(h.reply().request.tiles,wide)});
  assert.equal(h.choice(),null); assert.equal(h.read().tiles.length,7); assert.equal(h.read().mode,"frames");
  h.controller.grid();
  for (let n = 0; n < 2; n++) h.remove();
  const before = h.read().tiles.map(t => t.xPct);
  h.resize(square);
  assert.notDeepEqual(h.read().tiles.map(t => t.xPct), before);
  assert.equal(h.read().mode,"grid"); assert.equal(h.requests(),1);
  h.controller.frames();
  h.reply().done(null, "timeout");
  assert.deepEqual(h.notices,["timeout"]);
  assert.equal(h.read().mode,"grid");
});

test("bulk add from a frame wall asks once; refusal and late results never enter the saved selection", () => {
  const h = fixture("frames",6);
  h.controller.add(tiles(30), {all:true});
  assert.equal(h.choice().kind,"all");
  assert.equal(h.requests(),0);
  h.controller.dismiss(); assert.equal(h.read().tiles.length,6);
  h.controller.add(tiles(1,7));
  const stale = h.reply();
  h.controller.grid();
  stale.done({referenceComplete:true,tiles:stale.request.tiles});
  assert.equal(h.read().tiles.length,6); assert.equal(h.read().mode,"grid");
});

test("resize timeout in frame mode leaves the current geometry alone, and old viewport cannot commit", () => {
  const h = fixture("frames",5), previous = h.read().tiles;
  h.controller.sync();
  const old = h.reply();
  h.resize(square);
  const fresh = h.reply();
  assert.notEqual(old.request.key,fresh.request.key);
  old.done({referenceComplete:true,tiles:layoutWorkspaceGrid(old.request.tiles,wide)});
  fresh.done(null,"timeout");
  assert.equal(h.read().tiles,previous); assert.equal(h.read().mode,"frames");
  assert.equal(h.choice(),null); assert.deepEqual(h.notices,[]);
});

test("same-ratio Main/Sub switch during resize, explicit fit or addition commits without another job", () => {
  const sameShape = new Map([["2", {stream_dimensions:{main:{width:1920,height:1080},sub:{width:640,height:360}}}]]);
  for (const intent of ["resize", "explicit", "add"]) {
    const h = fixture(intent === "explicit" ? "grid" : "frames", 4, sameShape);
    let added = 0;
    if (intent === "resize") h.resize(square);
    if (intent === "explicit") h.controller.frames();
    if (intent === "add") h.controller.add(tiles(1,5), {done:()=>added++});
    const reply = h.reply();
    h.switchStream("2", "main");
    const placed = layoutWorkspaceGrid(reply.request.tiles, reply.request.bounds);
    reply.done({referenceComplete:true, tiles:placed});
    h.controller.sync();
    assert.equal(h.read().mode,"frames",intent);
    assert.equal(h.read().tiles.find(tile => tile.cameraId === "2").stream,"main",intent);
    assert.equal(h.read().tiles[1].wPct,placed[1].wPct,intent);
    assert.equal(h.requests(),1,intent);
    assert.equal(h.choice(),null,intent);
    assert.deepEqual(h.notices,[],intent);
    assert.equal(added,intent === "add" ? 1 : 0);
  }
});

test("a changed stream aspect cannot apply stale geometry even before the resize observer runs", () => {
  const differentShapes = new Map([["2", {stream_dimensions:{main:{width:1600,height:1200},sub:{width:640,height:360}}}]]);
  const h = fixture("frames",4,differentShapes);
  h.resize(square);
  const original = h.reply();
  h.switchStream("2", "main", false);
  original.done({referenceComplete:true,tiles:layoutWorkspaceGrid(original.request.tiles,square)});
  assert.equal(h.requests(),2);
  assert.equal(h.read().tiles[1].wPct,.1);
  assert.notEqual(h.reply().request.key,original.request.key);
  assert.equal(h.reply().request.options.measuredFrames.get("view2").width,4/3);
  const current = h.reply();
  const placed = layoutWorkspaceGrid(current.request.tiles,square);
  current.done({referenceComplete:true,tiles:placed});
  assert.equal(h.read().tiles[1].wPct,placed[1].wPct);
  assert.equal(h.read().tiles[1].stream,"main");
});

test("a real-time 1800 ms deadline uses only a certified answer received before it", () => {
  let callbacks, job, timer, time = 100;
  const cancellations = [], settled = [];
  const attempt = createWorkspaceFrameAttempt({ now:()=>time, timeOrigin:1000,
    setTimer:(fn,delay)=>{ assert.equal(delay,1800); timer=fn; return 7; },
    clearTimer:id=>assert.equal(id,7),
    makeClient:(done,_spawn,progress) => { callbacks={done,progress}; return {
      submit:r=>{job=r;}, cancel:()=>cancellations.push("cancel"), stop:()=>cancellations.push("stop"),
    }; },
  });
  attempt.start({key:"one"}, (...args)=>settled.push(args));
  assert.equal(job.deadline,2900);
  const best = {referenceComplete:true,tiles:tiles(3)};
  time=1800; callbacks.progress(best); time=1910;
  callbacks.done({referenceComplete:true,tiles:tiles(4)}); timer();
  assert.deepEqual(settled,[[best,"timeout"]]);
  assert.deepEqual(cancellations,["cancel"]);
  time=2000; attempt.start({key:"two"},(...args)=>settled.push(args));
  time=3850; callbacks.progress(best); timer();
  assert.deepEqual(settled.at(-1),[null,"timeout"]);
});
