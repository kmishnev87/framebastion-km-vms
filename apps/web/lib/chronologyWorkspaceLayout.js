import { sanitizeSidebarCameraOrder } from "./workspaceLayoutCore.js";
import { MAX_WORKSPACE_CAMERAS } from "./workspaceEqualGrid.js";

export const STORAGE_KEY = "vms_chronology_workspace_v1";
const LEGACY_STORAGE_KEY = "vms_chronology" + "2_workspace_v1";
export const WORKSPACE_KEY = "chronology";
const MIGRATION_MARKER_PREFIX = `${STORAGE_KEY}_backend_migrated`;
const LEGACY_CANVAS_W = 1600;
const LEGACY_CANVAS_H = 900;
const MIN_TILE_W = 220;
const MIN_TILE_H = 150;
const DEFAULT_W_PCT = 0.32;
const DEFAULT_H_PCT = 0.34;

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function normalizeTile(tile) {
  const hasPercent =
    Number.isFinite(tile?.xPct) &&
    Number.isFinite(tile?.yPct) &&
    Number.isFinite(tile?.wPct) &&
    Number.isFinite(tile?.hPct);

  if (hasPercent) {
    const wPct = clamp(Number(tile.wPct), 0.05, 1);
    const hPct = clamp(Number(tile.hPct), 0.05, 1);
    return {
      id: String(tile.id || `${tile.cameraId || "camera"}-${Date.now()}`),
      cameraId: String(tile.cameraId || ""),
      xPct: clamp(Number(tile.xPct), 0, 1 - wPct),
      yPct: clamp(Number(tile.yPct), 0, 1 - hPct),
      wPct,
      hPct,
      z: Number(tile.z || 2),
    };
  }

  const wPct = clamp(Number(tile?.w || 520) / LEGACY_CANVAS_W, 0.05, 1);
  const hPct = clamp(Number(tile?.h || 300) / LEGACY_CANVAS_H, 0.05, 1);
  return {
    id: String(tile?.id || `${tile?.cameraId || "camera"}-${Date.now()}`),
    cameraId: String(tile?.cameraId || ""),
    xPct: clamp(Number(tile?.x || 0) / LEGACY_CANVAS_W, 0, 1 - wPct),
    yPct: clamp(Number(tile?.y || 0) / LEGACY_CANVAS_H, 0, 1 - hPct),
    wPct,
    hPct,
    z: Number(tile?.z || 2),
  };
}

function readSavedTiles(userId) {
  if (typeof window === "undefined" || userId == null) return [];
  try {
    // Unattributed legacy caches must not be imported into another account.
    // Current backend layouts remain authoritative and are not rewritten here.
    const raw = localStorage.getItem(`${STORAGE_KEY}_user_${userId}`) || "[]";
    const parsed = JSON.parse(raw);
    const tiles = Array.isArray(parsed) ? dedupeTiles(parsed.map(normalizeTile)) : [];
    return tiles;
  } catch {
    return [];
  }
}

function migrationMarkerKey(userId) {
  return `${MIGRATION_MARKER_PREFIX}_${String(userId || "anonymous")}`;
}

function saveTiles(tiles, userId) {
  if (typeof window === "undefined" || userId == null) return;
  try {
    localStorage.setItem(`${STORAGE_KEY}_user_${userId}`, JSON.stringify(dedupeTiles(tiles.map(normalizeTile))));
  } catch {}
}

function dedupeTiles(tiles) {
  const seen = new Set();
  return tiles.filter((tile) => {
    const cameraId = String(tile?.cameraId || "");
    if (!cameraId) return true;
    if (seen.has(cameraId)) return false;
    seen.add(cameraId);
    return true;
  }).slice(0, MAX_WORKSPACE_CAMERAS);
}

function nextZIndex(tiles) {
  return tiles.reduce((max, tile) => Math.max(max, Number(tile.z || 2)), 2) + 1;
}

function backendPayload(tiles, sidebarCameraOrder = [], framePriorityCameraId = null, layoutMode = "manual") {
  return {
    layout_version: 1,
    tiles: dedupeTiles(tiles.map(normalizeTile)),
    sidebarCameraOrder: sanitizeSidebarCameraOrder(sidebarCameraOrder),
    framePriorityCameraId,
    layoutMode,
  };
}

export { normalizeTile, readSavedTiles, migrationMarkerKey, saveTiles, dedupeTiles, nextZIndex, backendPayload, clamp, MIN_TILE_W, MIN_TILE_H, DEFAULT_W_PCT, DEFAULT_H_PCT };
