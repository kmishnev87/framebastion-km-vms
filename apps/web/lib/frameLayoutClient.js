import { effectiveFrameRatio } from "./frameAspectRatio.js";

const geometry = ["xPct", "yPct", "wPct", "hPct"];

export function makeFrameRequest(tiles, cameraMap, bounds, options) {
  const measuredFrames = new Map();
  const views = tiles.map(({ id, cameraId, stream, xPct, yPct, wPct, hPct }) => {
    const tile = { id, cameraId, stream, xPct, yPct, wPct, hPct };
    const ratio = effectiveFrameRatio(tile, cameraMap.get(String(cameraId)), options.measuredFrames?.get(id));
    measuredFrames.set(id, { cameraId: String(cameraId), stream, width: ratio, height: 1 });
    return tile;
  });
  const identities = views.map(tile => [String(tile.id), String(tile.cameraId), measuredFrames.get(tile.id).width]);
  identities.sort((a, b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
  // Previous centers influence tie-breaking only. Applying a result must never restart its own job.
  const key = JSON.stringify([bounds.width, bounds.height, options.headerHeight, options.border,
    options.gap, options.minimumWidth, options.minimumHeight, options.preferredMinimumWidth,
    String(options.framePriorityCameraId ?? ""), identities]);
  return { key, tiles: views, bounds, options: { ...options, measuredFrames } };
}

// Commit positions atomically to current objects. Hidden tiles and changes to z, audio or stream survive.
export function mergeFrameGeometry(current, proposed) {
  const geometryById = new Map(proposed.map(tile => [tile.id, tile]));
  const currentById = new Map(current.map(tile => [tile.id, tile]));
  if (proposed.some(tile => String(currentById.get(tile.id)?.cameraId) !== String(tile.cameraId))) return current;
  let changed = false;
  const tiles = current.map(tile => {
    const rect = geometryById.get(tile.id);
    if (!rect || geometry.every(k => tile[k] === rect[k])) return tile;
    changed = true;
    return { ...tile, xPct: rect.xPct, yPct: rect.yPct, wPct: rect.wPct, hPct: rect.hPct };
  });
  return changed ? tiles : current;
}

function startWorker() {
  return new Worker(new URL("./frameLayout.worker.js", import.meta.url), { type: "module" });
}

export function createFrameLayoutClient(notify, spawn = startWorker, onProgress) {
  let worker, key, id = 0;
  function publish(result, version) {
    if (version === id) notify(result, () => version === id, key);
  }
  function stop() {
    id++;
    key = undefined;
    if (worker) worker.terminate();
    worker = undefined;
  }
  function cancel() {
    id++;
    key = undefined;
    worker?.postMessage({ id });
  }
  function submit(request) {
    if (request.key === key) return;
    const version = ++id;
    key = request.key;
    if (!request.tiles.length || request.bounds.width <= 0 || request.bounds.height <= 0) {
      if (worker) worker.postMessage({ id: version });
      publish({ status: request.tiles.length ? "hidden" : "empty" }, version);
      return;
    }
    try {
      if (!worker) {
        worker = spawn();
        const instance = worker;
        worker.onmessage = ({ data }) => {
          if (worker !== instance || data.id !== id) return;
          if (data.progress) onProgress?.(data.progress);
          else publish(data.result, data.id);
        };
        worker.onerror = () => {
          if (worker !== instance) return;
          instance.terminate();
          worker = undefined;
          publish({ status: "error" }, id);
        };
      }
      worker.postMessage({ id: version, request });
    } catch {
      if (worker) worker.terminate();
      worker = undefined;
      publish({ status: "error" }, version);
    }
  }
  return { submit, cancel, stop };
}
