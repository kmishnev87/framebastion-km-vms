import { readProductSourceFile } from "./helpers/readProductSources.mjs";
import assert from "node:assert/strict";
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, resolve } from "node:path";

const __dirname = dirname(fileURLToPath(import.meta.url));
const root = resolve(__dirname, "..");
const read = (relative) => readProductSourceFile(resolve(root, relative), "utf8");

const livePage = read("app/live/page.js");
const chronologyPage = read("app/chronology/page.js");
const liveCss = read("app/styles/90-live-workspace.css");
const chronologyCss = read("app/styles/100-chronology-workspace.css");

for (const source of [livePage, chronologyPage]) {
  assert.match(source, /createSidebarCameraDrag\(\{/);
  assert.doesNotMatch(source, /data-sidebar-reorder-handle/);
  assert.doesNotMatch(source, /ReorderHandle/);
  assert.doesNotMatch(source, /reorderCamera/);
  assert.match(source, /data-sidebar-reorder-dragging/);
  assert.match(source, /data-sidebar-reorder-drop-target/);
  assert.match(source, /data-sidebar-reorder-drop-position/);
  assert.match(source, /isReorderDragging/);
  assert.match(source, /--sidebar-insertion-offset/);
  assert.match(source, /data-sidebar-previewing/);
  assert.match(source, /tabIndex=\{0\} role="group"[^\n]*aria-keyshortcuts="ArrowUp ArrowDown"/);
  assert.match(source, /data-workspace-align-button="grid-2x2"/);
  assert.match(source, /data-workspace-align-icon="grid-2x2"/);
}

const sidebarDrag = read("lib/sidebarCameraDrag.js");
assert.match(sidebarDrag, /setSidebarCameraOrder\(state\.plan\.order\)/);
assert.match(sidebarDrag, /onDragStart: event => event\.preventDefault\(\)/);
assert.match(livePage, /getData\(LIVE_CAMERA_DROP_MIME\)/);
assert.match(chronologyPage, /getData\(CHRONOLOGY_CAMERA_DROP_MIME\)/);

assert.match(liveCss, /\.liveWorkspaceCameraItem\.isReorderDragging/);
assert.match(chronologyCss, /\.chronologyCameraItem\.isReorderDragging/);
assert.match(liveCss, /translate: 0 var\(--sidebar-insertion-offset, 0px\)/);
assert.match(liveCss, /prefers-reduced-motion: reduce/);
assert.match(liveCss, /\.workspaceSidebarDragHandle \{\s*display: none;/);
assert.match(liveCss, /@media \(pointer: coarse\) \{\s*\.workspaceSidebarDragHandle \{ display: block/);
assert.match(liveCss, /\.workspaceAlignGridIconLine\.vertical\.left/);
assert.match(liveCss, /\.workspaceAlignGridIconLine\.horizontal\.bottom/);

assert.match(liveCss, /\.liveWorkspaceShell\.systemFullscreen[\s\S]*overflow: hidden/);
assert.match(liveCss, /\.liveWorkspaceShell\.systemFullscreen \.liveWorkspaceCanvas[\s\S]*min-height: 0/);
assert.match(livePage, /fullscreenchange/);
assert.match(livePage, /data-live-fullscreen-active/);
assert.match(livePage, /data-live-sidebar-collapsed/);

assert.match(chronologyPage, /isTimelineCollapsed/);
assert.match(chronologyPage, /data-chronology-timeline-collapsed/);
assert.doesNotMatch(chronologyPage, /data-chronology-fullscreen-exit="true"/);
assert.doesNotMatch(chronologyPage, /chronologyFullscreenExitButton/);
assert.match(chronologyPage, /chronologyAlignButton chronologyFullscreenButton/);
assert.match(chronologyPage, /chronologyTimelineTab/);
assert.match(chronologyPage, /setIsTimelineCollapsed\(false\)/);
assert.match(chronologyCss, /\.chronologyTimelinePanel/);
assert.match(chronologyCss, /\.chronologyShell\.systemFullscreen\.timelineCollapsed \.chronologyToolbar/);
assert.match(chronologyCss, /\.chronologyShell\.systemFullscreen\.timelineCollapsed \.chronologyTimelineWrap/);
assert.match(chronologyCss, /\.chronologyTimelineTab/);
assert.doesNotMatch(chronologyCss, /\.chronologyFullscreenExitButton/);
assert.match(liveCss, /\.liveWorkspaceShell\.systemFullscreen\.sidebarOpen \.liveWorkspaceCameraPanel[\s\S]*background: rgba\(15, 23, 42/);
assert.match(chronologyCss, /\.chronologyShell\.systemFullscreen\.sidebarOpen \.chronologyCameraPanel[\s\S]*background: rgba\(15, 23, 42/);
assert.match(chronologyCss, /\.chronologyShell\.systemFullscreen \.chronologyTimelineWrap \.chronologyTimelineCard[\s\S]*background: rgba\(15, 23, 42/);
