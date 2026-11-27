import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const source = (file) => fs.readFileSync(new URL(file, import.meta.url), "utf8");
const lib = source("../lib/liveCameraCatalog.js").replace("export function", "function");
const page = source("../app/live/page.js");
const load = page.slice(page.indexOf("  async function loadCameras"), page.indexOf("  async function loadWorkspaceLayout"));

test("catalogue and layout identities survive status-only polls, with old NAS fallback", async () => {
  const revision = "a".repeat(32);
  const geometry = { shapes: [{points: [[1, 2], [3, 4]]}] };
  const catalogue = [{id: 1, name: "A", ai_overlay: geometry}, {id: 2, name: "B"}];
  const retained = {id: 3, name: "retained event camera", status: "idle"};
  let remaining = [
    {catalog_revision: revision, catalog: catalogue, statuses: [{id: 1, status: "ready"}, {id: 2, status: "idle"}]},
    {catalog_revision: revision, statuses: [{id: 2, status: "idle"}, {id: 1, status: "ready"}]},
    {catalog_revision: revision, statuses: [{id: 2, status: "offline"}, {id: 1, status: "ready"}]},
    [{id: 1, name: "legacy", status: "ready"}],
  ];
  const requests = [];
  let displayed = [];
  const context = {
    workspaceSession: "authenticated-session", workspaceGenerationRef: {current: 1},
    cameraCatalogRevisionRef: {current: ""}, cameraLoadRef: {current: null},
    cameraLoadErrorRef: {current: ""}, eventCameraRef: {current: retained},
    AbortController, URLSearchParams, isWorkspaceCurrent: () => true,
    apiFetch: async (path) => { requests.push(path); return remaining.shift(); },
    setCameras: (value) => { displayed = typeof value === "function" ? value(displayed) : value; },
    showWorkspaceError: (error) => assert.fail(error), setCamerasLoaded: () => {},
  };
  vm.runInNewContext(lib + "\n" + load + "\nthis.loadCameras = loadCameras;", context);
  await context.loadCameras();
  assert.equal(displayed[2], retained);
  const initial = displayed;
  await context.loadCameras();
  assert.equal(displayed, initial);
  await context.loadCameras();
  assert.equal(displayed[0], initial[0]);
  assert.equal(displayed[0].ai_overlay, geometry);
  assert.equal(displayed[1].status, "offline");
  await context.loadCameras();
  assert.equal(displayed[0].name, "legacy");
  assert.equal(displayed[1], retained);
  assert.match(requests[0], /snapshot=true$/);
  assert.match(requests[1], /catalog_revision=a{32}$/);
  assert.equal(context.cameraCatalogRevisionRef.current, "");
});
