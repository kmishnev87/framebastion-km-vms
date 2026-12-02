import { createFrameLayoutClient } from "./frameLayoutClient.js";
import { isWorkspaceGridMode, layoutWorkspaceGrid, workspaceAdditions, workspaceGridColumns, WORKSPACE_FRAME_BUDGET_MS } from "./workspaceEqualGrid.js";

export function createWorkspaceFrameAttempt({
  now = () => performance.now(), timeOrigin = performance.timeOrigin,
  setTimer = setTimeout, clearTimer = clearTimeout, makeClient = createFrameLayoutClient,
} = {}) {
  let job = null;
  const client = makeClient(result => {
    if (!job) return;
    if (now() >= job.end) return finish(job.best, "timeout");
    if (result?.referenceComplete) return finish(result, null);
    finish(job.best, result?.status === "error" ? "error" : "timeout");
  }, undefined, result => {
    if (job && now() < job.end && result?.referenceComplete) job.best = result;
  });
  function finish(result, reason) {
    const previous = job;
    if (!previous) return;
    cancel();
    previous.done(result, reason);
  }
  function cancel() {
    if (!job) return;
    clearTimer(job.timer);
    job = null;
    client.cancel();
  }
  return {
    start(request, done) {
      cancel();
      const end = now() + WORKSPACE_FRAME_BUDGET_MS;
      const current = { end, done, best: null, timer: null };
      job = current;
      current.timer = setTimer(() => {
        if (job === current) finish(current.best, "timeout");
      }, WORKSPACE_FRAME_BUDGET_MS);
      client.submit({ ...request, deadline: timeOrigin + end });
    },
    cancel,
    dispose() { cancel(); client.stop(); },
  };
}

const membership = tiles => JSON.stringify(tiles.map(tile => [tile.id, String(tile.cameraId)]));

// Commands are identical for Live and Chronology. A prospective addition is
// not a selected camera until it has a checked result or the user chooses Grid.
export function createWorkspaceLayoutController({ read, commit, notify, showChoice, attempt = createWorkspaceFrameAttempt() }) {
  let pending = null, choice = null, autoKey = null;

  function resetInteraction() {
    attempt.cancel();
    pending?.cancelled?.();
    pending = null;
    dismiss();
    autoKey = null;
  }

  function applyGrid(state, tiles = [], done, mode = isWorkspaceGridMode(state.mode) ? state.mode : "grid") {
    // Fixed columns are laid out by the scroll container. Saved percentage
    // coordinates belong to the modes that fit inside the viewport.
    if (workspaceGridColumns(mode)) {
      commit(mode, tiles, [], done);
      return;
    }
    const measure = state.measure();
    const visible = [...state.visible, ...tiles];
    const placed = measure ? layoutWorkspaceGrid(visible, measure.bounds, measure.options) : visible;
    commit("grid", tiles, placed, done);
  }

  function ask(state, tiles, kind, done, valid, cancelled) {
    const origin = membership(state.tiles);
    const token = { kind, cancelled };
    choice = token;
    showChoice({
      kind, added: tiles.length, count: state.visible.length + tiles.length,
      accept() {
        const next = read();
        if (choice !== token) return;
        dismiss(true);
        if (next.ready && next.mode === state.mode && membership(next.tiles) === origin && valid()) {
          applyGrid(next, tiles, done);
        } else cancelled?.();
      },
    });
  }

  function dismiss(accepting = false) {
    if (!choice) return;
    if (accepting !== true) choice.cancelled?.();
    choice = null;
    showChoice(null);
  }

  function fit(state, intent, additions = [], done, valid = () => true, cancelled) {
    const visible = [...state.visible, ...additions];
    const request = state.request(visible);
    if (!request || !visible.length) return false;
    const current = { intent, mode: state.mode, origin: membership(state.tiles), cancelled };
    pending = current;
    attempt.start(request, (result, reason) => {
      if (pending !== current) return;
      pending = null;
      const next = read();
      if (!next.ready || next.mode !== current.mode || membership(next.tiles) !== current.origin || !valid()) {
        cancelled?.();
        return;
      }
      const latest = next.request([...next.visible, ...additions]);
      // The geometry key already covers tile/source identity, effective
      // ratios and viewport. A different stream with the same ratio can
      // reuse this geometry; the commit preserves the tile's current stream.
      if (result?.referenceComplete && latest?.key === request.key) {
        autoKey = "frames:" + latest.key;
        commit("frames", additions, result.tiles, done);
        return;
      }
      if (intent === "add") {
        if (state.visible.length) ask(next, additions, "timeout", done, valid, cancelled);
        else applyGrid(next, additions, done);
      } else if (intent === "explicit") {
        notify(reason === "error" ? "error" : "timeout");
      } else if (latest && latest.key !== request.key) {
        // An observer already recorded new measurements during this attempt.
        // Only accept new inputs; the timed-out key never retries by itself.
        sync();
      }
    });
    return true;
  }

  function sync() {
    const state = read();
    if (!state.ready) return;
    if (!state.visible.length || state.mode === "manual") {
      if (pending?.intent === "auto") resetInteraction();
      return;
    }
    if (choice || pending && pending.intent !== "auto") return;
    if (workspaceGridColumns(state.mode)) return;
    if (state.mode === "grid") {
      const measure = state.measure();
      if (!measure) return;
      const key = JSON.stringify(["grid", measure.bounds, measure.options, membership(state.visible)]);
      if (autoKey === key) return;
      autoKey = key;
      applyGrid(state);
      return;
    }
    const request = state.request(state.visible);
    if (!request || autoKey === "frames:" + request.key) return;
    autoKey = "frames:" + request.key;
    fit(state, "auto");
  }

  function add(candidates, { all = false, done, valid = () => true, cancelled } = {}) {
    const state = read();
    if (!state.ready || !valid()) return false;
    const { tiles, limited } = workspaceAdditions(state.tiles, candidates);
    if (limited) notify("limit");
    if (!tiles.length) return false;
    resetInteraction();
    if (all) {
      if (state.mode === "frames" && state.visible.length) ask(state, tiles, "all", done, valid, cancelled);
      else applyGrid(state, tiles, done);
    } else if (isWorkspaceGridMode(state.mode)) {
      applyGrid(state, tiles, done);
    } else if (state.mode === "frames") {
      if (!fit(state, "add", tiles, done, valid, cancelled)) {
        if (state.visible.length) ask(state, tiles, "timeout", done, valid, cancelled);
        else applyGrid(state, tiles, done);
      }
    } else {
      commit("manual", tiles, [], done);
    }
    return true;
  }

  return {
    sync, add, dismiss, cancel: resetInteraction,
    grid(mode = "grid") {
      const state = read();
      resetInteraction();
      if (state.ready && state.visible.length && isWorkspaceGridMode(mode)) applyGrid(state, [], undefined, mode);
    },
    frames() {
      const state = read();
      resetInteraction();
      if (!state.ready || !state.visible.length) return;
      if (state.mode === "frames") commit("manual", [], []);
      else if (!fit(state, "explicit")) notify("timeout");
    },
    dispose() { resetInteraction(); attempt.dispose(); },
  };
}
