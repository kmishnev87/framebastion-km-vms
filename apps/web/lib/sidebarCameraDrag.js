import { isOnSidebarPanel, measureSidebarInsertion, sidebarInsertionPlan, sidebarPoint } from "./sidebarInsertion.js";
import {
  consumeTouchDoubleTapSuppressionToken,
  createTouchDoubleTapSuppressionToken,
} from "./videoZoomPanCore.js";

const POINTER_DRAG_THRESHOLD_PX = 8;
const DOUBLE_TAP_MS = 360;
const DOUBLE_TAP_DISTANCE_PX = 22;
const INTERACTIVE = "button, select, input, textarea, a";

function sidebarDropToken(cameraId, position) {
  return `${String(cameraId || "")}:${position === "after" ? "after" : "before"}`;
}

export function sidebarDropParts(token) {
  const [cameraId, position] = String(token || "").split(":");
  return { cameraId, position: position === "after" ? "after" : "before" };
}

export function disposeSidebarCameraDrag(gesture) {
  const state = gesture.pointer;
  gesture.pointer = null;
  gesture.lastTap = null;
  state?.dispose?.();
}

// The workspace owns the camera order, tile creation and persistence. The
// gesture ref outlives a render; the handlers use the current workspace data.
export function createSidebarCameraDrag({
  gestureRef,
  isReady,
  orderedCameras,
  canReorder,
  workspaceBounds,
  cameraLabel,
  setSidebarCameraOrder,
  setDraggedSidebarCameraId,
  setSidebarDropTargetCameraId,
  setSidebarPointerDragMode,
  setSidebarDragPreview,
  addToWorkspace,
  addFromSidebar,
  measure = measureSidebarInsertion,
  now = Date.now,
}) {
  const gesture = gestureRef.current;

  function reorderSidebarCamera(targetCameraId, position, sourceCameraId) {
    if (!isReady()) return;
    const sourceId = String(sourceCameraId || "");
    const targetId = String(targetCameraId || "");
    if (!sourceId || !targetId || sourceId === targetId) return;
    if (canReorder && !canReorder(sourceId, targetId)) return;
    const current = orderedCameras.map((camera) => String(camera.id));
    const from = current.indexOf(sourceId);
    const to = current.indexOf(targetId);
    if (from < 0 || to < 0) return;
    const next = [...current];
    const [moved] = next.splice(from, 1);
    const targetIndex = next.indexOf(targetId);
    const insertAt = position === "after" ? targetIndex + 1 : targetIndex;
    next.splice(insertAt, 0, moved);
    setSidebarCameraOrder(next);
    setDraggedSidebarCameraId("");
    setSidebarDropTargetCameraId("");
  }

  function clearSidebarPointerDrag() {
    const state = gesture.pointer;
    gesture.pointer = null;
    state?.dispose?.();
    if (state?.dragAllowed && state.row?.hasPointerCapture?.(state.pointerId)) {
      state.row.releasePointerCapture?.(state.pointerId);
    }
    setDraggedSidebarCameraId("");
    setSidebarDropTargetCameraId("");
    setSidebarPointerDragMode("");
    setSidebarDragPreview(null);
  }

  function cancelSidebarPointerDrag(event) {
    if (event?.pointerId != null && gesture.pointer?.pointerId !== event.pointerId) return;
    gesture.lastTap = null;
    clearSidebarPointerDrag();
  }

  function consumeSidebarTouchDoubleClick(event, cameraId) {
    const nativeEvent = event?.nativeEvent || event;
    const point = { x: Number(nativeEvent?.clientX || 0), y: Number(nativeEvent?.clientY || 0) };
    const suppression = consumeTouchDoubleTapSuppressionToken(
      gesture.doubleTapSuppression,
      { time: now(), point, ownerKey: String(cameraId) }
    );
    if (!suppression.consumed) return false;
    gesture.doubleTapSuppression = suppression.nextToken;
    event.preventDefault();
    event.stopPropagation();
    nativeEvent?.stopImmediatePropagation?.();
    return true;
  }

  function isPointInsideWorkspace(clientX, clientY) {
    const bounds = workspaceBounds();
    return Boolean(
      bounds &&
        clientX >= bounds.left &&
        clientX <= bounds.right &&
        clientY >= bounds.top &&
        clientY <= bounds.bottom
    );
  }

  function startSidebarPointerDrag(event, camera, stream) {
    if (event.button !== 0 || !isReady() || gesture.pointer) return;
    const handle = Boolean(event.target?.closest?.("[data-sidebar-drag-handle]"));
    if (!handle && event.target?.closest?.(INTERACTIVE)) return;
    const dragAllowed = event.pointerType !== "touch" || handle;
    if (event.pointerType !== "mouse" && dragAllowed) event.preventDefault();
    if (event.pointerType === "mouse" && !event.nativeEvent?.sourceCapabilities?.firesTouchEvents) {
      gesture.doubleTapSuppression = null;
    }
    gesture.pointer = {
      pointerId: event.pointerId,
      cameraId: String(camera.id),
      stream,
      label: camera.name || cameraLabel,
      meta: camera.host || "",
      startX: event.clientX,
      startY: event.clientY,
      active: false,
      dragAllowed,
      handle,
      row: event.currentTarget,
    };
    if (dragAllowed) event.currentTarget?.setPointerCapture?.(event.pointerId);
  }

  function publishDrag(state, x, y) {
    state.x = x; state.y = y;
    const preview = { cameraId: state.cameraId, label: state.label, meta: state.meta, x, y };
    const point = sidebarPoint(state.surface, x, y);
    if (!isOnSidebarPanel(state.surface, x, y) && isPointInsideWorkspace(x, y)) {
      state.plan = null;
      setSidebarPointerDragMode("workspace");
      setSidebarDropTargetCameraId("");
      setSidebarDragPreview({ ...preview, mode: "workspace" });
      return;
    }
    const allowed = id => !canReorder || canReorder(state.cameraId, id);
    state.plan = point ? sidebarInsertionPlan(state.surface.rows, state.cameraId, point.y, allowed, state.plan) : null;
    const plan = state.plan;
    setSidebarPointerDragMode(point ? "reorder" : "cancel");
    setSidebarDropTargetCameraId(plan ? sidebarDropToken(plan.targetId, plan.position) : "");
    setSidebarDragPreview({ ...preview, mode: point ? "reorder" : "cancel", offsets: plan?.offsets });
  }

  function armDrag(state) {
    const doc = state.row?.ownerDocument, view = doc?.defaultView;
    if (!view || !doc) return;
    let frame = null;
    function scroll() {
      if (gesture.pointer !== state) return;
      const point = sidebarPoint(state.surface, state.x, state.y);
      if (point) {
        const panel = state.surface.panel;
        const band = Math.min(32, (point.bottom - point.top) / 3);
        const step = state.y < point.top + band ? -Math.ceil((point.top + band - state.y) / 2.5)
          : state.y > point.bottom - band ? Math.ceil((state.y - point.bottom + band) / 2.5) : 0;
        if (step) {
          const before = panel.scrollTop;
          panel.scrollTop += step;
          if (panel.scrollTop !== before) publishDrag(state, state.x, state.y);
        }
      }
      frame = view.requestAnimationFrame(scroll);
    }
    function onEscape(event) {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      cancelSidebarPointerDrag();
    }
    const cancel = () => cancelSidebarPointerDrag();
    doc.addEventListener("keydown", onEscape, true);
    view.addEventListener("blur", cancel);
    view.addEventListener("resize", cancel);
    frame = view.requestAnimationFrame(scroll);
    state.dispose = () => {
      view.cancelAnimationFrame(frame);
      doc.removeEventListener("keydown", onEscape, true);
      view.removeEventListener("blur", cancel);
      view.removeEventListener("resize", cancel);
    };
  }

  function updateSidebarPointerDrag(event) {
    const state = gesture.pointer;
    if (!state || state.pointerId !== event.pointerId) return;
    const distance = Math.hypot(event.clientX - state.startX, event.clientY - state.startY);
    if (!state.active && distance < POINTER_DRAG_THRESHOLD_PX) return;
    if (!state.dragAllowed) { gesture.pointer = null; gesture.lastTap = null; return; }

    if (!state.active) {
      state.active = true;
      gesture.lastTap = null;
      state.surface = measure(state.row);
      setDraggedSidebarCameraId(state.cameraId);
      armDrag(state);
    }
    publishDrag(state, event.clientX, event.clientY);
  }

  function finishSidebarPointerDrag(event, cameraId, stream) {
    const state = gesture.pointer;
    if (!state || state.pointerId !== event.pointerId) return;
    if (state.active) {
      gesture.lastTap = null;
      if (!isOnSidebarPanel(state.surface, event.clientX, event.clientY) && isPointInsideWorkspace(event.clientX, event.clientY)) {
        addToWorkspace(state.cameraId, state.stream, event.clientX, event.clientY);
      } else if (state.plan && isReady() && sidebarPoint(state.surface, event.clientX, event.clientY) &&
        (!canReorder || canReorder(state.cameraId, state.plan.targetId))) {
        const current = orderedCameras.map(camera => String(camera.id));
        if (current.length === state.plan.original.length && current.every((id,i) => id === state.plan.original[i])) {
          setSidebarCameraOrder(state.plan.order);
        }
      }
      clearSidebarPointerDrag();
      return;
    }

    clearSidebarPointerDrag();
    if (state.handle || event.pointerType === "mouse") return;
    const time = now();
    const point = { x: event.clientX, y: event.clientY };
    const previous = gesture.lastTap;
    if (
      previous?.cameraId === String(cameraId) &&
      time - previous.time <= DOUBLE_TAP_MS &&
      Math.hypot(Number(previous.point.x) - Number(point.x), Number(previous.point.y) - Number(point.y)) <= DOUBLE_TAP_DISTANCE_PX
    ) {
      gesture.lastTap = null;
      gesture.doubleTapSuppression = createTouchDoubleTapSuppressionToken({ ownerKey: String(cameraId), time, point });
      addFromSidebar(cameraId, stream);
      return;
    }
    gesture.lastTap = { cameraId: String(cameraId), time, point };
  }

  function sidebarCameraHandlers(camera, stream) {
    const cameraId = String(camera.id);
    return {
      onPointerDown: (event) => startSidebarPointerDrag(event, camera, stream),
      onPointerMove: updateSidebarPointerDrag,
      onPointerUp: (event) => finishSidebarPointerDrag(event, camera.id, stream),
      onPointerCancel: cancelSidebarPointerDrag,
      onLostPointerCapture: cancelSidebarPointerDrag,
      onKeyDown: event => {
        if (event.target === event.currentTarget) sidebarCameraHandleKeyDown(event, cameraId);
      },
      onDoubleClick: (event) => {
        if (event.target?.closest?.(INTERACTIVE)) return;
        if (consumeSidebarTouchDoubleClick(event, camera.id)) return;
        event.preventDefault();
        addFromSidebar(camera.id, stream);
      },
      onDragStart: event => event.preventDefault(),
    };
  }

  function sidebarCameraHandleKeyDown(event, cameraId) {
    if (!["ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    const index = orderedCameras.findIndex((item) => String(item.id) === String(cameraId));
    const target = orderedCameras[index + (event.key === "ArrowUp" ? -1 : 1)];
    if (target) reorderSidebarCamera(target.id, event.key === "ArrowUp" ? "before" : "after", cameraId);
  }

  return { sidebarCameraHandlers, sidebarCameraHandleKeyDown };
}
