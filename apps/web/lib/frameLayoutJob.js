import { frameLayoutSearch } from "./liveAspectLayout.js";
import { WORKSPACE_FRAME_BUDGET_MS } from "./workspaceEqualGrid.js";

// A resize or a player transition can briefly leave and return to exactly
// the same inputs. Previous centers participate in the tie-break, even though
// they are deliberately excluded from the page's submission key.
export function createFrameLayoutAttemptCache(now = () => performance.now()) {
  const entries = new Map();
  function key(request) {
    if (!request?.key) return null;
    const previous = request.tiles.map(tile => [String(tile.id), tile.xPct, tile.yPct, tile.wPct, tile.hPct]);
    previous.sort((a, b) => a[0] < b[0] ? -1 : a[0] > b[0] ? 1 : 0);
    return JSON.stringify([request.key, previous]);
  }
  return {
    get(request) {
      const id = key(request), entry = entries.get(id);
      if (!entry || now() > entry.until) { entries.delete(id); return null; }
      entries.delete(id);
      entries.set(id, entry);
      return entry.result;
    },
    set(request, result) {
      const id = key(request);
      if (!id || !result || !(result.referenceComplete || result.status === "unresolved" && result.searchLimited)) return;
      entries.delete(id);
      // An unresolved/limited result is merely a short cooldown for a
      // repeated expensive attempt, never a certified layout.
      entries.set(id, { result, until: result.searchLimited ? now() + 5000 : Infinity });
      if (entries.size > 6) entries.delete(entries.keys().next().value);
    },
  };
}

// Limit the cost on large/mixed walls without weakening the layout policy.
// A checked layout is kept only after the exact reference stage has finished.
export function createFrameLayoutJob(request, {
  cpuLimitMs = WORKSPACE_FRAME_BUDGET_MS, wallLimitMs = WORKSPACE_FRAME_BUDGET_MS, now = () => performance.now(),
} = {}) {
  const { tiles, bounds, options } = request;
  const search = frameLayoutSearch(tiles, [], bounds, options);
  const start = now();
  let cpu = 0, best = null, finished = null;
  return {
    latest: () => best,
    advance(sliceMs) {
      if (finished) return finished;
      const startSlice = now();
      while (now() - start < wallLimitMs && cpu + now() - startSlice < cpuLimitMs) {
        const step = search.next();
        if (step.done) return (finished = step.value);
        if (step.value?.referenceComplete) best = step.value;
        if (now() - startSlice >= sliceMs) break;
      }
      const end = now();
      cpu += end - startSlice;
      if (cpu < cpuLimitMs && end - start < wallLimitMs) return null;
      const pending = best ? { ...best, searchLimited: true }
        : { status: "unresolved", referenceComplete: false, searchLimited: true };
      search.return();
      return (finished = pending);
    },
  };
}
