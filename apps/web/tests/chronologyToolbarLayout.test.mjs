import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
const read = p => fs.readFileSync(new URL(p, import.meta.url), "utf8");
const live = read("../app/live/page.js"), page = read("../app/chronology/page.js");
const css = read("../app/styles/100-chronology-workspace.css");
const body = name => {
  const result = page.match(new RegExp(`  function ${name}\\([^)]*\\) \\{([\\s\\S]*?)\\n  \\}`));
  assert.ok(result, name);
  return result[1];
};
const buttons = (source, prefix) => {
  const start = source.indexOf(`<div className="${prefix}PanelActions">`);
  return [...source.slice(start, source.indexOf(`<div className="${prefix}CameraList"`, start)).matchAll(/<button\b([\s\S]*?)>([\s\S]*?)<\/button>/g)];
};
test("Chronology has the accepted five icons, order and localized tooltips", () => {
  const a = buttons(live, "liveWorkspace"), b = buttons(page, "chronology");
  assert.equal(b.length, 5);
  b.forEach(([, attrs, contents], i) => {
    assert.equal(contents.trim(), a[i][2].trim());
    for (const name of ["title", "aria-label", "onClick"])
      assert.equal(attrs.match(new RegExp(`${name}=\\{[^}]+\\}`))?.[0], a[i][1].match(new RegExp(`${name}=\\{[^}]+\\}`))?.[0]);
  });
  assert.match(css, /grid-template-columns: repeat\(5, minmax\(0, 1fr\)\)/);
  assert.match(css, /\.chronologyPanelHeader \{[^}]*justify-content: center;[^}]*min-height: 30px/s);
});
test("frame mode can turn off without moving views and never seeks or changes playback keys", () => {
  const calls = [];
  new Function("workspaceLayout", body("alignFrames"))({frames: () => calls.push("frames")});
  assert.deepEqual(calls, ["frames"]);
  for (const name of ["readFrameRequest", "autoLayoutTiles", "alignFrames"])
    assert.doesNotMatch(body(name), /resolvePlaybackForTimestamp|cancelPlaybackCoordinator|setCurrentTs|playbackKey\s*[:=]/);
  assert.match(page, /setLayoutMode\("manual"\);\s*updateTile\(dragState/);
  assert.match(page, /setLayoutMode\("manual"\);\s*updateTile\(resizeState/);
});
test("sizing uses this archive source, not stale metadata; no video falls back to saved Main", async () => {
  for (const [playbackKey, measuredKey] of [["current","current"],["current","old"],["old","current"]]) {
    const tile = { id: "view", cameraId: "1" }, camera = { id: 1, stream_dimensions: { main: { width: 1920, height: 1080 } } };
    const run = new Function("nextTiles", "cameraMap", "tileRefs", "playbackMapRef",
      "frameWorkspaceBounds", "makeFrameRequest", "recordedStream", "framePriorityCameraId", "element", body("readFrameRequest"));
    const player = { getAttribute: name => name === "data-natural-resolution" ? "1024x1024" : name === "data-playback-key" ? playbackKey : measuredKey };
    const { makeFrameRequest } = await import("../lib/frameLayoutClient.js");
    const request = run([tile], new Map([["1", camera]]), { current: new Map([["view", { querySelector: () => player }]]) },
      { current: { view: { playbackKey: "current" } } }, () => ({ width: 1000, height: 700 }), makeFrameRequest, () => "main", "1",
      { querySelector: () => null });
    assert.equal(request.options.measuredFrames.get("view").width, playbackKey === "current" && measuredKey === "current" ? 1 : 16/9);
    assert.equal(request.options.framePriorityCameraId, "1");
  }
  assert.match(page, /FRAME_ATTRIBUTES = \["data-natural-resolution", "data-playback-key", "data-frame-resolution-key"\]/);
});
test("closing a view no longer references the absent page-local setter", () => {
  const calls = [];
  const tiles = [{ id: "a" }, { id: "b" }];
  new Function("workspaceLayout", "tileId", "tilesRef", "invalidateSeekActions", "playbackResolverRef", "setIsPlaying", "setTiles", "setFullscreenTileId", "eventPlaybackRef", body("removeTile"))(
    {cancel() {}}, "a", { current: tiles }, () => calls.push("seek"), { current: { invalidate: () => calls.push("lookup") } },
    value => calls.push(value), fn => assert.deepEqual(fn(tiles), [{ id: "b" }]),
    fn => { assert.equal(fn("a"), null); assert.equal(fn("b"), "b"); }, { current: null });
  assert.deepEqual(calls, [], "closing one tile must not stop the remaining playback group");
  assert.doesNotMatch(page, /setPlaybackMap\(/);
});
test("closing all invalidates pending work, stops playback and only clears views", () => {
  const names = ["invalidateSeekActions", "cancelPlaybackCoordinator", "playbackResolverRef", "tilesRef", "setIsPlaying", "setFullscreenTileId", "setDragState", "setResizeState", "setDownloadChooserOpen", "setTiles"];
  const calls = [], tilesRef = { current: [{ id: "a" }] };
  const values = names.map(name => name === "tilesRef" ? tilesRef : name === "playbackResolverRef" ? { current: { invalidate: () => calls.push(["invalidate"]) } } : value => calls.push([name, value]));
  new Function("workspaceLayout", ...names, body("removeAllTiles"))({cancel() {}}, ...values);
  assert.deepEqual(tilesRef.current, []);
  assert.ok(calls.some(([name, value]) => name === "setIsPlaying" && value === false));
  assert.ok(calls.some(([name, value]) => name === "setTiles" && Array.isArray(value) && value.length === 0));
  assert.doesNotMatch(body("removeAllTiles"), /apiFetch|DELETE|setCurrentTs|setDate\(|setTime\(/);
});
