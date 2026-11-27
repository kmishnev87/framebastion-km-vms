import assert from "node:assert/strict";
import test from "node:test";
import { createSidebarCameraDrag, sidebarDropParts } from "../lib/sidebarCameraDrag.js";
import { sidebarInsertionPlan } from "../lib/sidebarInsertion.js";
import { sameChronologyCameraGroup } from "../lib/chronologyCameraCatalog.js";

const cameras = [
  { id: 1, name: "Main only" },
  { id: 2, name: "Main/Sub", host: "camera" },
  { id: 3, name: "Archive", deleted: true },
  { id: 4, name: "Second archive", deleted: true },
];

function fixture({ live = true, ready = true } = {}) {
  const state = { dragging: "", target: "", mode: "", preview: null };
  const gestureRef = { current: { pointer: null, lastTap: null, doubleTapSuppression: null } };
  const order = [], added = [], captures = [], releases = [], data = new Map();
  const captured = new Set();
  const dataTransfer = {
    setData: (type, value) => data.set(type, value),
    getData: (type) => data.get(type) || "",
    get types() { return Array.from(data.keys()); },
  };
  const row = (id) => ({
    getAttribute: () => String(id),
    getBoundingClientRect: () => ({ top: id * 40, height: 38 }),
    setPointerCapture: (id) => { captures.push(id); captured.add(id); },
    releasePointerCapture: (id) => { releases.push(id); captured.delete(id); },
    hasPointerCapture: id => captured.has(id),
    contains: (target) => target?.inside === id,
  });
  const event = ({ id = 1, x = 30, y = id * 40 + 18, pointerType = "mouse", handle = false, control = false, ...rest } = {}) => ({
    pointerId: 9, button: 0, pointerType, clientX: x, clientY: y, dataTransfer,
    currentTarget: row(id), target: {
      closest: (selector) => selector === "[data-sidebar-drag-handle]" ? handle : control,
    },
    preventDefault() { this.prevented = true; },
    stopPropagation() { this.stopped = true; },
    ...rest,
  });
  let time = 500;
  const drag = createSidebarCameraDrag({
    gestureRef,
    isReady: () => ready,
    orderedCameras: cameras,
    canReorder: live ? undefined : (a, b) => sameChronologyCameraGroup(cameras, a, b),
    workspaceBounds: () => ({ left: 200, right: 600, top: 20, bottom: 300 }),
    cameraLabel: "Camera",
    setSidebarCameraOrder: (next) => order.push(next),
    setDraggedSidebarCameraId: (next) => { state.dragging = next; },
    setSidebarDropTargetCameraId: (next) => { state.target = typeof next === "function" ? next(state.target) : next; },
    setSidebarPointerDragMode: (next) => { state.mode = next; },
    setSidebarDragPreview: (next) => { state.preview = next; },
    addToWorkspace: (id, stream, x, y) => added.push(live ? [id, stream, x, y] : [id, x, y]),
    addFromSidebar: (id, stream) => added.push(live ? [id, stream] : [id]),
    measure: () => {
      const bounds = {left:0,right:100,top:0,bottom:200};
      return {panel:{getBoundingClientRect:()=>bounds,scrollTop:0},list:{getBoundingClientRect:()=>bounds},
        rows:cameras.map(({id})=>({id:String(id),top:id*40,bottom:id*40+38}))};
    },
    now: () => time,
  });
  const handlers = (id, stream = live ? "sub" : undefined) => drag.sidebarCameraHandlers(cameras[id - 1], stream);
  return { ...drag, state, order, added, captures, releases, event, handlers, dataTransfer, tick: (ms) => { time += ms; } };
}

test("one pointer gesture commits the shown insertion, not the row under the release point", () => {
  const f = fixture(), h = f.handlers(4);
  const native = f.event({id:4});
  h.onDragStart(native);
  assert.equal(native.prevented,true);
  assert.deepEqual(f.dataTransfer.types,[]);
  h.onPointerDown(f.event({id:4}));
  h.onPointerMove(f.event({id:4,y:50}));
  assert.deepEqual(sidebarDropParts(f.state.target), { cameraId:"1", position:"before" });
  assert.deepEqual({...f.state.preview.offsets},{"1":40,"2":40,"3":40});
  assert.deepEqual(f.order,[]);
  h.onPointerUp(f.event({id:4,y:75}));
  assert.deepEqual(f.order,[["4","1","2","3"]]);
  assert.equal(f.state.preview,null);
});

test("fifth-to-first shifts four rows by the measured source block; no-op shows no destination", () => {
  let top = 0;
  const rows = [50, 64, 90, 45, 88].map((height,i) => {
    const row = {id:String(i+1),top,bottom:top+height};
    top += height+6;
    return row;
  });
  const plan = sidebarInsertionPlan(rows,"5",20,()=>true);
  assert.deepEqual(plan.order,["5","1","2","3","4"]);
  assert.deepEqual({...plan.offsets},{"1":94,"2":94,"3":94,"4":94});
  assert.deepEqual(sidebarInsertionPlan(rows,"1",330,()=>true).order,["2","3","4","5","1"]);
  assert.equal(sidebarInsertionPlan(rows,"2",40,()=>true),null);
});

test("mouse and touch put a tile at the drop point with the stored stream", () => {
  for (const live of [true, false]) for (const pointerType of ["mouse", "touch"]) {
    const f = fixture({ live }), start = f.event({ id: 2, pointerType, handle: pointerType === "touch" });
    const handlers = f.handlers(2);
    handlers.onPointerDown(start);
    handlers.onPointerMove(f.event({ id: 2, x: 33, pointerType }));
    assert.equal(f.state.preview, null);
    handlers.onPointerMove(f.event({ id: 2, x: 250, y: 151, pointerType }));
    assert.equal(f.state.preview?.mode, "workspace");
    // Native props can change between start and drop; the dragged stream is frozen.
    f.handlers(2, "main").onPointerUp(f.event({ id: 2, x: 250, y: 151, pointerType }));
    assert.deepEqual(f.added, [live ? ["2", "sub", 250, 151] : ["2", 250, 151]]);
    assert.deepEqual(f.captures, [9]);
    assert.deepEqual(f.releases, [9]);
    assert.equal(f.state.preview, null);
  }
});

test("touch reorder and arrow keys honor the Chronology groups and hydration", () => {
  function touchMove(f, id, targetY) {
    const handlers = f.handlers(id);
    handlers.onPointerDown(f.event({ id, pointerType: "touch", handle: true }));
    handlers.onPointerMove(f.event({ id, y: targetY, pointerType: "touch" }));
    handlers.onPointerUp(f.event({ id, y: targetY, pointerType: "touch" }));
  }
  const timeline = fixture({ live: false });
  touchMove(timeline, 2, 145);
  assert.deepEqual(timeline.order, [], "active camera cannot cross the archive divider");
  touchMove(timeline, 4, 128);
  assert.deepEqual(timeline.order, [["1", "2", "4", "3"]]);
  const moveUp = timeline.event({ key: "ArrowUp" });
  timeline.sidebarCameraHandleKeyDown(moveUp, 3);
  assert.equal(moveUp.prevented, true);
  assert.equal(timeline.order.length, 1);
  timeline.sidebarCameraHandleKeyDown(timeline.event({ key: "ArrowDown" }), 1);
  assert.deepEqual(timeline.order.at(-1), ["2", "1", "3", "4"]);
  for (const live of [true, false]) {
    const unloaded = fixture({ live, ready: false });
    touchMove(unloaded, 2, 45);
    unloaded.sidebarCameraHandleKeyDown(unloaded.event({ key: "ArrowDown" }), 1);
    assert.deepEqual(unloaded.order, [], "initial layout is never overwritten by reorder");
  }
});

test("cancel, an unrelated pointer, and touch scrolling cannot add a camera", () => {
  const f = fixture(), handlers = f.handlers(2);
  handlers.onPointerDown(f.event({ id: 2, pointerType: "touch" }));
  handlers.onPointerMove(f.event({ id: 2, x: 250, pointerType: "touch" }));
  handlers.onPointerUp(f.event({ id: 2, x: 250, pointerType: "touch" }));
  assert.deepEqual(f.captures, []);
  handlers.onPointerDown(f.event({ id: 2, pointerType: "touch", handle: true }));
  handlers.onPointerMove(f.event({ id: 2, x: 250, pointerType: "touch" }));
  handlers.onPointerUp(f.event({ id: 2, x: 250, pointerType: "touch", pointerId: 10 }));
  assert.equal(f.state.preview?.mode, "workspace");
  handlers.onPointerCancel();
  handlers.onPointerUp(f.event({ id: 2, x: 250, pointerType: "touch" }));
  assert.equal(f.state.preview, null);
  assert.deepEqual(f.added, []);
  assert.deepEqual(f.order, []);
});

test("touch double tap adds once, suppresses compatibility mouse event, leaves genuine dblclick working", () => {
  for (const live of [true, false]) {
    const f = fixture({ live }), handle = f.handlers(2), expected = live ? [2, "sub"] : [2];
    const tap = () => {
      handle.onPointerDown(f.event({ id: 2, pointerType: "touch" }));
      handle.onPointerUp(f.event({ id: 2, pointerType: "touch" }));
    };
    tap();
    assert.deepEqual(f.added, []);
    f.tick(150);
    tap();
    assert.deepEqual(f.added, [expected]);
    const browserDouble = f.event({ id: 2 });
    handle.onDoubleClick(browserDouble);
    assert.equal(browserDouble.stopped, true);
    assert.deepEqual(f.added, [expected]);
    handle.onDoubleClick(f.event({ id: 2, control: true }));
    assert.equal(f.added.length, 1);
    handle.onPointerDown(f.event({ id: 2 }));
    handle.onPointerUp(f.event({ id: 2 }));
    handle.onDoubleClick(f.event({ id: 2 }));
    assert.deepEqual(f.added, [expected, expected]);
  }
});
