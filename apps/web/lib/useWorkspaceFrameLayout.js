import { useLayoutEffect, useMemo, useRef, useState } from "react";
import { mergeFrameGeometry } from "./frameLayoutClient.js";
import { workspaceAdditions } from "./workspaceEqualGrid.js";
import { createWorkspaceLayoutController } from "./workspaceLayoutController.js";

// Percentage positions resolve against the padding box. Keep its fractional CSS pixels.
export function frameWorkspaceBounds(element) {
  const box = element.getBoundingClientRect(), css = getComputedStyle(element);
  const border = key => parseFloat(css[key]) || 0;
  return {
    width: Math.max(0, box.width - border("borderLeftWidth") - border("borderRightWidth")),
    height: Math.max(0, box.height - border("borderTopWidth") - border("borderBottomWidth")),
  };
}

// Native fullscreen can temporarily grow the canvas and clamp scrollTop.
// Wait for the regular canvas to return before restoring its previous view.
export function useWorkspaceColumnScroll(workspaceRef, columns, fullscreenTileId) {
  const saved = useRef(null);
  useLayoutEffect(() => {
    if (!columns) { saved.current = null; return; }
    if (fullscreenTileId || !saved.current || !workspaceRef.current) return;
    const view = saved.current, canvas = workspaceRef.current;
    const observer = new ResizeObserver(() => restore(false));
    const frame = requestAnimationFrame(() => restore(false));
    const timeout = setTimeout(() => restore(true), 250);
    observer.observe(canvas);
    function restore(fallback) {
      if (saved.current !== view) return;
      if (!fallback && (canvas.clientWidth !== view.width || canvas.clientHeight !== view.height)) return;
      canvas.scrollTop = view.top;
      saved.current = null;
      observer.disconnect();
      clearTimeout(timeout);
    }
    return () => { observer.disconnect(); cancelAnimationFrame(frame); clearTimeout(timeout); };
  }, [columns, fullscreenTileId, workspaceRef]);

  return () => {
    const canvas = workspaceRef.current;
    if (columns && !fullscreenTileId && canvas) {
      saved.current = { top: canvas.scrollTop, width: canvas.clientWidth, height: canvas.clientHeight };
    }
  };
}

export function useWorkspaceFrameLayout(options) {
  const { ready, session, mode, workspaceRef, inputKey, attributes } = options;
  const latest = useRef(options), schedule = useRef(null);
  const [choice, setChoice] = useState(null);
  const controller = useMemo(() => createWorkspaceLayoutController({
    read() {
      const current = latest.current;
      const element = current.workspaceRef.current;
      const measure = () => {
        if (!element) return null;
        const bounds = frameWorkspaceBounds(element);
        if (!(bounds.width > 0 && bounds.height > 0)) return null;
        const bar = element.querySelector(current.tileBarSelector);
        return { bounds, options: { headerHeight: bar?.getBoundingClientRect().height || 34 } };
      };
      return { ...current, visible: current.selectVisible(current.tiles), measure,
        request: tiles => measure() ? current.readRequest(element, tiles) : null };
    },
    commit(mode, additions, placed, done) {
      const current = latest.current;
      const update = previous => {
        const added = workspaceAdditions(previous, additions).tiles;
        return mergeFrameGeometry(added.length ? [...previous, ...added] : previous, placed);
      };
      latest.current = { ...current, mode, tiles: update(current.tiles) };
      current.setTiles(update);
      current.setMode(mode);
      done?.();
    },
    notify: reason => latest.current.notify(reason),
    showChoice: setChoice,
  }), []);

  useLayoutEffect(() => {
    latest.current = options;
  });

  useLayoutEffect(() => () => controller.dispose(), [controller, session]);

  useLayoutEffect(() => {
    const element = workspaceRef.current;
    if (!ready || !element) return;
    let scheduled = null;
    function queue(delay = 0) {
      clearTimeout(scheduled);
      scheduled = setTimeout(() => {
        scheduled = null;
        controller.sync();
      }, delay);
    }
    schedule.current = queue;
    const observer = new ResizeObserver(() => queue(80));
    const metadata = new MutationObserver(() => {
      if (latest.current.mode === "frames" && scheduled === null) queue();
    });
    observer.observe(element);
    metadata.observe(element, { subtree: true, childList: true, attributes: true, attributeFilter: attributes });
    queue();
    return () => {
      schedule.current = null;
      clearTimeout(scheduled);
      observer.disconnect();
      metadata.disconnect();
    };
  }, [ready, workspaceRef, attributes, controller]);
  useLayoutEffect(() => { schedule.current?.(); }, [mode, inputKey]);
  return { ...controller, choice };
}
