import { readProductSourceFile } from "./helpers/readProductSources.mjs";
import assert from "node:assert/strict";
import fs from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = resolve(__dirname, "..");
const read = (relative) => readProductSourceFile(resolve(root, relative), "utf8");

const livePage = read("app/live/page.js");
const chronologyPage = read("app/chronology/page.js");
const timeline = read("components/ChronologyTimeline.js");
const liveCss = read("app/styles/90-live-workspace.css");
const chronologyCss = read("app/styles/100-chronology-workspace.css");
const timelineCss = read("app/styles/80-chronology-timeline.css");

for (const source of [livePage, chronologyPage, liveCss, chronologyCss]) {
  assert.doesNotMatch(source, /SidebarAddButton/);
  assert.doesNotMatch(source, /tablet-add-camera/);
  assert.doesNotMatch(source, /tablet-add-stream/);
  assert.doesNotMatch(source, /data-live-tile-fullscreen-button/);
  assert.doesNotMatch(source, /data-chronology-tile-fullscreen-button/);
}

const sidebarDrag = read("lib/sidebarCameraDrag.js");
for (const source of [livePage, chronologyPage]) {
  assert.match(source, /createSidebarCameraDrag\(\{/);
  assert.match(source, /data-touch-add-path="double-tap-card"/);
  assert.match(source, /onKeyDown=\{\(event\) => sidebarCameraHandleKeyDown\(event, camera\.id\)\}/);
}
assert.match(livePage, /function addTileFromSidebar\(cameraId, stream\)/);
assert.match(livePage, /sidebarCameraHandlers\(camera, initialStream\)/);
assert.match(livePage, /getData\(LIVE_CAMERA_STREAM_DROP_MIME\)/);
assert.match(livePage, /className=\{`liveWorkspaceSidebarDragGhost \$\{sidebarDragPreview\.mode\}`\}/);
assert.match(livePage, /liveWorkspaceStreamInfo/);
assert.match(livePage, /liveWorkspaceStreamPipe/);
assert.match(chronologyPage, /function addTileFromSidebar\(cameraId\)/);
assert.match(chronologyPage, /sidebarCameraHandlers\(camera\)/);
assert.match(chronologyPage, /className=\{`chronologySidebarDragGhost \$\{sidebarDragPreview\.mode\}`\}/);

assert.match(sidebarDrag, /onPointerCancel: cancelSidebarPointerDrag/);
assert.match(sidebarDrag, /createTouchDoubleTapSuppressionToken\(\{/);
assert.match(sidebarDrag, /gesture\.lastTap = null;/);
assert.match(sidebarDrag, /const dragAllowed = event\.pointerType !== "touch" \|\| handle;/);
assert.match(sidebarDrag, /if \(event\.pointerType !== "mouse" && dragAllowed\) event\.preventDefault\(\)/);
assert.match(sidebarDrag, /setSidebarDragPreview\(\{ \.\.\.preview, mode: "workspace" \}\)/);
assert.match(sidebarDrag, /addToWorkspace\(state\.cameraId, state\.stream, event\.clientX, event\.clientY\)/);
assert.match(sidebarDrag, /setSidebarCameraOrder\(state\.plan\.order\)/);
assert.match(sidebarDrag, /onDragStart: event => event\.preventDefault\(\)/);
assert.match(sidebarDrag, /consumeTouchDoubleTapSuppressionToken/);
assert.match(sidebarDrag, /if \(!suppression\.consumed\) return false;/);
assert.doesNotMatch(sidebarDrag, /if \(!touchGenerated && !tokenMatches\) return false;/);
assert.match(sidebarDrag, /setPointerCapture\?\.\(event\.pointerId\)/);
assert.match(sidebarDrag, /releasePointerCapture\?\.\(state\.pointerId\)/);
for (const source of [livePage, chronologyPage]) {
  assert.match(source, /window\.addEventListener\("pointermove"/);
  assert.match(source, /window\.addEventListener\("pointerup", onUp, \{ once: true \}\)/);
  assert.match(source, /window\.addEventListener\("pointercancel", onUp, \{ once: true \}\)/);
  assert.match(source, /data-sidebar-pointer-drag-mode/);
  assert.match(source, /data-sidebar-reorder-drop-position/);
  assert.match(source, /onPointerDown=\{\(event\) => event\.stopPropagation\(\)\}/);
}

assert.match(livePage, /data-live-audio-button="true"/);
assert.match(livePage, /function toggleTileFullscreen\(tileId\)/);
assert.match(livePage, /data-live-tile-video-id=\{tile\.id\}/);
assert.match(livePage, /const tileFullscreenReturnStateRef = useRef\(null\)/);
assert.match(livePage, /const returnState = \{ isSystemFullscreen, isSidebarCollapsed \};\s*tileFullscreenReturnStateRef\.current = returnState;\s*if \(!returnState\.isSystemFullscreen\) setIsSystemFullscreen\(false\);\s*setFullscreenTileId\(tileId\);/s);
assert.match(livePage, /if \(!tileFullscreenReturnStateRef\.current\?\.isSystemFullscreen\) setIsSystemFullscreen\(false\);\s*setFullscreenTileId\(tileId\);/s);
assert.match(livePage, /event\.key !== "Escape"/);
assert.match(livePage, /if \(fullscreenTileId\) \{\s*event\.preventDefault\(\);\s*void exitTileFullscreen\(\);\s*return;/);
assert.match(livePage, /const returnState = tileFullscreenReturnStateRef\.current;\s*tileFullscreenReturnStateRef\.current = null;\s*setIsSystemFullscreen\(Boolean\(returnState\?\.isSystemFullscreen\)\);\s*setIsSidebarCollapsed\(returnState\?\.isSystemFullscreen \? returnState\.isSidebarCollapsed : false\);\s*setFullscreenTileId\(null\);/s);
assert.match(livePage, /if \(event\.target\?\.closest\?\.\("button, select, input, textarea, a"\)\) return;\s*if \(dragState \|\| resizeState\) return;\s*if \(event\.pointerType === "mouse" \|\| event\.pointerType === "touch"\) return;\s*event\.stopPropagation\(\);/s);
assert.match(livePage, /if \(event\.pointerType === "mouse" && event\.buttons === 0\) \{\s*setDragState\(null\);\s*return;\s*\}/s);
assert.match(livePage, /onPointerUpCapture=\{\(event\) => handleTileSurfacePointerUp\(event, tile\.id\)\}/);
assert.doesNotMatch(livePage, /onTouchEndCapture=/);
assert.doesNotMatch(livePage, /function handleTileSurfaceTouchEnd/);
assert.match(livePage, /onDoubleClickCapture=\{\(event\) => \{/);
assert.match(livePage, /onPointerUp=\{\(event\) => handleTileSurfacePointerUp\(event, tile\.id\)\}/);
assert.match(livePage, /onDesktopDoubleClick=\{\(\) => toggleTileFullscreen\(tile\.id\)\}/);
assert.match(livePage, /onTouchDoubleTap=\{\(\) => toggleTileFullscreen\(tile\.id\)\}/);
assert.match(livePage, /requestFullscreen\?\.\(\)/);
assert.match(livePage, /event\.target\?\.closest\?\.\("\[data-live-tile-video-id\], button, select, input, textarea, a"\)/);

assert.match(chronologyPage, /function toggleTileFullscreen\(tileId\)/);
assert.match(chronologyPage, /data-chronology-tile-video-id=\{tile\.id\}/);
assert.match(chronologyPage, /const tileFullscreenReturnStateRef = useRef\(null\)/);
assert.match(chronologyPage, /const root = shellRef\.current;[\s\S]*?fullscreenModeRef\.current = "tile";[\s\S]*?setFullscreenTileId\(tileId\);[\s\S]*?await root\.requestFullscreen\?\.\(\)/);
assert.match(chronologyPage, /if \(fullscreenElement === shellRef\.current\) \{\s*const tileMode = fullscreenModeRef\.current === "tile";\s*setIsSystemFullscreen\(!tileMode\);\s*if \(!tileMode\) setFullscreenTileId\(null\);/s);
assert.match(chronologyPage, /if \(fullscreenTileId\) exitTileFullscreen\(\);\s*else if \(isSystemFullscreen\) exitSystemFullscreen\(\);/s);
assert.match(chronologyPage, /if \(returnState\?\.isSystemFullscreen\) \{\s*setIsSystemFullscreen\(true\);\s*setIsSidebarCollapsed\(returnState\.isSidebarCollapsed\);\s*return;\s*\}/s);
assert.match(chronologyPage, /if \(event\.target\?\.closest\?\.\("button, select, input, textarea, a"\)\) return;\s*if \(dragState \|\| resizeState\) return;\s*if \(event\.pointerType === "mouse" \|\| event\.pointerType === "touch"\) return;\s*event\.stopPropagation\(\);/s);
assert.match(chronologyPage, /if \(event\.pointerType === "mouse" && event\.buttons === 0\) \{\s*setDragState\(null\);\s*return;\s*\}/s);
assert.match(chronologyPage, /onPointerUpCapture=\{\(event\) => handleTileSurfacePointerUp\(event, tile\.id\)\}/);
assert.doesNotMatch(chronologyPage, /onTouchEndCapture=/);
assert.doesNotMatch(chronologyPage, /function handleTileSurfaceTouchEnd/);
assert.match(chronologyPage, /onDoubleClickCapture=\{async \(event\) => \{/);
assert.match(chronologyPage, /onPointerUp=\{\(event\) => handleTileSurfacePointerUp\(event, tile\.id\)\}/);
assert.match(chronologyPage, /onDesktopDoubleClick=\{\(\) => toggleTileFullscreen\(tile\.id\)\}/);
assert.match(chronologyPage, /onTouchDoubleTap=\{\(\{ zone \}\) => handleTileVideoTouchDoubleTap\(tile\.id, zone\)\}/);
assert.match(chronologyPage, /if \(zone === "left"\) \{\s*seekBySeconds\(-10\);/s);
assert.match(chronologyPage, /if \(zone === "right"\) \{\s*seekBySeconds\(10\);/s);
assert.match(chronologyPage, /requestFullscreen\?\.\(\)/);
assert.match(chronologyPage, /event\.target\?\.closest\?\.\("\[data-chronology-tile-video-id\], button, select, input, textarea, a"\)/);

assert.match(timeline, /data-chronology-timeline-pointer="true"/);
assert.match(timeline, /onPointerDown=\{handlePointerDown\}/);
assert.match(timeline, /onPointerMove=\{handlePointerMove\}/);
assert.match(timeline, /onPointerUp=\{\(event\) => finishPointerInteraction\(event\)\}/);
assert.match(timeline, /onPointerCancel=\{\(event\) => finishPointerInteraction\(event, true\)\}/);
assert.doesNotMatch(timeline, /addEventListener\("mousemove"/);
assert.doesNotMatch(timeline, /addEventListener\("mouseup"/);
assert.doesNotMatch(timeline, /onMouseDown=/);

assert.match(liveCss, /\.liveWorkspaceCameraItem\[data-sidebar-pointer-drag-mode="workspace"\]/);
assert.match(liveCss, /\.liveWorkspaceCameraItem[\s\S]*touch-action: none/);
assert.match(liveCss, /@media \(max-width: 640px\) \{\s*\.liveWorkspaceCameraPanel \{\s*--live-camera-scroll-gutter: 32px;\s*\}\s*\.liveWorkspacePanelHeader,\s*\.liveWorkspaceCameraList \{[^}]*padding-inline-end: var\(--live-camera-scroll-gutter\);/);
assert.match(liveCss, /\.liveWorkspaceSidebarDragGhost[\s\S]*position: fixed/);
assert.match(liveCss, /\.liveWorkspaceTileVideo:fullscreen/);
assert.match(liveCss, /touch-action: none/);
assert.match(liveCss, /\.liveWorkspaceTile \{[\s\S]*?touch-action: pan-y;/);
assert.match(liveCss, /\.liveWorkspaceTileVideo \{[\s\S]*?touch-action: pan-y;/);
assert.match(liveCss, /touch-action: manipulation/);
assert.match(chronologyCss, /\.chronologyCameraItem\[data-sidebar-pointer-drag-mode="workspace"\]/);
assert.match(chronologyCss, /\.chronologyCameraItem[\s\S]*touch-action: none/);
assert.match(chronologyCss, /@media \(max-width: 640px\) \{\s*\.chronologyCameraPanel \{\s*--chronology-camera-scroll-gutter: 32px;\s*\}\s*\.chronologyPanelHeader,\s*\.chronologyCameraList \{[^}]*padding-inline-end: var\(--chronology-camera-scroll-gutter\);/);
assert.match(chronologyCss, /\.chronologySidebarDragGhost[\s\S]*position: fixed/);
assert.match(chronologyCss, /\.chronologyShell\.systemFullscreen \.chronologyTimelineWrap \.chronologyTimelineBody[\s\S]*background: linear-gradient/);
assert.match(chronologyCss, /touch-action: none/);
assert.match(chronologyCss, /\.chronologyTile \{[\s\S]*?touch-action: pan-y;/);
assert.match(chronologyCss, /\.chronologyTileVideo \{[\s\S]*?touch-action: pan-y;/);
assert.match(timelineCss, /\.chronologyTimelineBody[\s\S]*touch-action: pan-y/);
