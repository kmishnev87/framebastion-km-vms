"use client";

import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { savedFrameRatio } from "../../lib/frameAspectRatio";
import { createSidebarCameraDrag, disposeSidebarCameraDrag, sidebarDropParts } from "../../lib/sidebarCameraDrag";
import { makeFrameRequest } from "../../lib/frameLayoutClient";
import { frameWorkspaceBounds, useWorkspaceColumnScroll, useWorkspaceFrameLayout } from "../../lib/useWorkspaceFrameLayout";
import { MAX_WORKSPACE_CAMERAS, isWorkspaceGridMode, normalizeWorkspaceLayoutMode, readWorkspaceLayoutMode, saveWorkspaceLayoutMode, workspaceGridColumns } from "../../lib/workspaceEqualGrid";
import { createSerializedLayoutWriter } from "../../lib/serializedLayoutWriter";
import { useAuthSession } from "../../lib/useAuthSession";
import useCameraEventHandoff from "../../lib/useCameraEventHandoff";
import { cameraEventId, eventErrorKey } from "../../lib/cameraEvents";
import { cameraPreviewId } from "../../lib/cameraPreviewLive";
import { onlineModeCopy } from "../../lib/onlineMode";
import { mergeLiveCameraStatuses } from "../../lib/liveCameraCatalog";
import Layout from "../../components/Layout";
import FramePriorityButton from "../../components/FramePriorityButton";
import WorkspaceGridChoice, { workspaceLayoutNotice } from "../../components/WorkspaceGridChoice";
import WorkspaceColumnButtons from "../../components/WorkspaceColumnButtons";
import OperatorProblemBanners from "../../components/OperatorProblemBanners";
import { OperationToast } from "../../components/OperationFeedback";
import TilePlayer from "../../components/TilePlayer";
import { aiLiveCopy, aiLiveStatusCopy } from "../../lib/aiLiveView";
import { CameraPtzBadge, CameraPtzControls } from "../../components/cameras/CameraPtz";
import FloatingCameraPtz from "../../components/cameras/FloatingCameraPtz";
import { usePtzCapabilities, usePtzController } from "../../lib/useCameraPtz";
import { apiFetch, getAuthToken } from "../../lib/api";
import { useI18n } from "../../lib/i18n";
import {
  LIVE_CAMERA_DROP_MIME,
  LIVE_CAMERA_STREAM_DROP_MIME,
  mergeSidebarCameraOrder,
  normalizeFramePriorityCameraId,
  resizeWorkspaceTile,
  sanitizeSidebarCameraOrder,
  visibleWorkspaceTiles,
} from "../../lib/workspaceLayoutCore";

const STORAGE_KEY = "vms_live_workspace_v1";
const FRAME_ATTRIBUTES = ["data-live-frame-size"];
const WORKSPACE_KEY = "live";
const MIGRATION_MARKER_PREFIX = `${STORAGE_KEY}_backend_migrated`;
const LEGACY_CANVAS_W = 1600;
const LEGACY_CANVAS_H = 900;
const MIN_TILE_W = 220;
const MIN_TILE_H = 150;
const DEFAULT_W_PCT = 0.28;
const DEFAULT_H_PCT = 0.29;
const DOUBLE_TAP_MS = 360;
const DOUBLE_TAP_DISTANCE_PX = 22;

const LIVE_TEXT = {
  cameras: "\u041a\u0430\u043c\u0435\u0440\u044b",
  align: "\u0412\u044b\u0440\u043e\u0432\u043d\u044f\u0442\u044c",
  addAll: "\u0412\u0441\u0435",
  loadError: "\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u043a\u0430\u043c\u0435\u0440\u044b",
  empty: "\u041f\u0435\u0440\u0435\u0442\u0430\u0449\u0438\u0442\u0435 \u043a\u0430\u043c\u0435\u0440\u0443 \u043d\u0430 canvas",
  camera: "\u041a\u0430\u043c\u0435\u0440\u0430",
  close: "\u0417\u0430\u043a\u0440\u044b\u0442\u044c",
  audioOn: "\u0412\u043a\u043b\u044e\u0447\u0438\u0442\u044c \u0437\u0432\u0443\u043a",
  audioOff: "\u0412\u044b\u043a\u043b\u044e\u0447\u0438\u0442\u044c \u0437\u0432\u0443\u043a",
  audioUnavailable: "\u0410\u0443\u0434\u0438\u043e \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u043e",
  audioDisabled: "\u0410\u0443\u0434\u0438\u043e \u043e\u0442\u043a\u043b\u044e\u0447\u0435\u043d\u043e",
  audioBlocked: "\u0411\u0440\u0430\u0443\u0437\u0435\u0440 \u0437\u0430\u0431\u043b\u043e\u043a\u0438\u0440\u043e\u0432\u0430\u043b \u0437\u0432\u0443\u043a",
  enterFullscreen: "\u0412\u043e \u0432\u0435\u0441\u044c \u044d\u043a\u0440\u0430\u043d",
  exitFullscreen: "\u0412\u044b\u0439\u0442\u0438 \u0438\u0437 fullscreen",
  collapseSidebar: "\u0421\u043a\u0440\u044b\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c \u043a\u0430\u043c\u0435\u0440",
  expandSidebar: "\u041e\u0442\u043a\u0440\u044b\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c \u043a\u0430\u043c\u0435\u0440",
  unavailable: "\u041a\u0430\u043c\u0435\u0440\u0430 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u0430",
  resize: "\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0440\u0430\u0437\u043c\u0435\u0440",
  duplicate: "\u041a\u0430\u043c\u0435\u0440\u0430 \u0443\u0436\u0435 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0430",
};

function AlignGridIcon() {
  return (
    <span className="workspaceAlignGridIcon" data-workspace-align-icon="grid-2x2" aria-hidden="true">
      <span className="workspaceAlignGridIconLine vertical left" />
      <span className="workspaceAlignGridIconLine vertical right" />
      <span className="workspaceAlignGridIconLine horizontal top" />
      <span className="workspaceAlignGridIconLine horizontal bottom" />
    </span>
  );
}

function LiveAudioIcon() {
  return (
    <svg className="liveWorkspaceAudioIcon" viewBox="0 0 24 24" aria-hidden="true">
      <path className="liveWorkspaceAudioSpeaker" d="M4 9.5v5h4l5 4.5V5L8 9.5H4Z" />
      <path className="liveWorkspaceAudioWave one" d="M16 9c.9.9 1.4 1.9 1.4 3s-.5 2.1-1.4 3" />
      <path className="liveWorkspaceAudioWave two" d="M18.7 6.5c1.6 1.5 2.5 3.4 2.5 5.5s-.9 4-2.5 5.5" />
    </svg>
  );
}

function detectStreams(camera) {
  const result = [];
  if (camera?.rtsp_main_url) result.push({ key: "main", label: "Main" });
  if (camera?.rtsp_sub_url) result.push({ key: "sub", label: "Sub" });
  if (!result.length) result.push({ key: "main", label: "Main" });
  return result;
}

function defaultStream(camera) {
  const streams = detectStreams(camera);
  const preferred = String(camera?.default_live_stream || "").toLowerCase();
  if (streams.some((item) => item.key === preferred)) return preferred;
  if (streams.some((item) => item.key === "sub")) return "sub";
  return streams[0]?.key || "main";
}

function displayedStream(tile, camera, streams = detectStreams(camera)) {
  return streams.some(item => item.key === tile.stream) ? tile.stream : defaultStream(camera);
}

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

function pointerDistance(a, b) {
  if (!a || !b) return Number.POSITIVE_INFINITY;
  return Math.hypot(Number(a.x) - Number(b.x), Number(a.y) - Number(b.y));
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
      id: String(tile.id || `${tile.cameraId}-${tile.stream}-${Date.now()}`),
      cameraId: String(tile.cameraId || ""),
      stream: tile.stream || "sub",
      xPct: clamp(Number(tile.xPct), 0, 1 - wPct),
      yPct: clamp(Number(tile.yPct), 0, 1 - hPct),
      wPct,
      hPct,
      z: Number(tile.z || 2),
    };
  }

  const wPct = clamp(Number(tile?.w || 420) / LEGACY_CANVAS_W, 0.05, 1);
  const hPct = clamp(Number(tile?.h || 260) / LEGACY_CANVAS_H, 0.05, 1);
  return {
    id: String(tile?.id || `${tile?.cameraId || "camera"}-${tile?.stream || "sub"}-${Date.now()}`),
    cameraId: String(tile?.cameraId || ""),
    stream: tile?.stream || "sub",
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
    const parsed = JSON.parse(localStorage.getItem(`${STORAGE_KEY}_user_${userId}`) || "[]");
    return Array.isArray(parsed) ? dedupeTiles(parsed.map(normalizeTile)) : [];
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

function defaultAudioFact() {
  return {
    audioAvailable: false,
    audioDisabledByConfig: false,
    audioReason: "unknown",
  };
}

export default function LivePage() {
  const { text, t, locale } = useI18n();
  const onlineCopy = onlineModeCopy(locale);
  const TEXT = useMemo(
    () => Object.fromEntries(Object.entries(LIVE_TEXT).map(([key, value]) => [key, text(value)])),
    [text]
  );
  const workspaceRef = useRef(null);
  const shellRef = useRef(null);
  const tileRefs = useRef(new Map());
  const tileVideoRefs = useRef(new Map());
  const hydratedRef = useRef(false);
  const backendReadyRef = useRef(false);
  const eventViewRef = useRef(false);
  const eventCameraRef = useRef(null);
  const cameraCatalogRevisionRef = useRef("");
  const cameraLoadRef = useRef(null);
  const previewHandledRef = useRef("");
  const saveTimerRef = useRef(null);
  const pendingLayoutSaveRef = useRef(null);
  const lastBackendLayoutPayloadRef = useRef("");
  const sidebarGestureRef = useRef({ pointer: null, lastTap: null, doubleTapSuppression: null });
  const lastTileTapRef = useRef(null);
  const tileFullscreenReturnStateRef = useRef(null);
  const [cameras, setCameras] = useState([]);
  const ptzCapabilities = usePtzCapabilities(cameras, { reuseVerified: true });
  const [ptzCameraId, setPtzCameraId] = useState(null);
  const [ptzPointCameraId, setPtzPointCameraId] = useState(null);
  const [ptzAreaCameraId, setPtzAreaCameraId] = useState(null);
  const [ptzPreferences, setPtzPreferences] = useState({});
  const [ptzPositions, setPtzPositions] = useState({});
  const [camerasLoaded, setCamerasLoaded] = useState(false);
  const [workspaceLayoutReady, setWorkspaceLayoutReady] = useState(false);
  const [tiles, setTiles] = useState([]);
  const [layoutMode, setLayoutMode] = useState("manual");
  const frameLayoutActive = layoutMode === "frames";
  const columnGrid = workspaceGridColumns(layoutMode);
  const [framePriorityCameraId, setFramePriorityCameraId] = useState(null);
  const [sidebarCameraOrder, setSidebarCameraOrder] = useState([]);
  const [lastPersistedSidebarCameraOrder, setLastPersistedSidebarCameraOrder] = useState([]);
  const layoutWriterRef = useRef(null);
  const workspaceSession = useAuthSession();
  const workspaceGenerationRef = useRef(0);
  const cacheOwnerRef = useRef(null);
  const [operationToast, setOperationToast] = useState(null);
  const cameraLoadErrorRef = useRef("");
  const [dragState, setDragState] = useState(null);
  const [resizeState, setResizeState] = useState(null);
  const [draggedSidebarCameraId, setDraggedSidebarCameraId] = useState("");
  const [sidebarDropTargetCameraId, setSidebarDropTargetCameraId] = useState("");
  const [sidebarPointerDragMode, setSidebarPointerDragMode] = useState("");
  const [sidebarDragPreview, setSidebarDragPreview] = useState(null);
  const [isSystemFullscreen, setIsSystemFullscreen] = useState(false);
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(false);
  const [fullscreenTileId, setFullscreenTileId] = useState(null);
  const [backgrounded, setBackgrounded] = useState(false);
  useEffect(() => {
    const changed = () => setBackgrounded(document.hidden);
    changed();
    document.addEventListener("visibilitychange", changed);
    return () => document.removeEventListener("visibilitychange", changed);
  }, []);
  const rememberColumnScroll = useWorkspaceColumnScroll(workspaceRef, columnGrid, fullscreenTileId);
  const sidebarHidden = isSystemFullscreen && isSidebarCollapsed;
  const ptzInSidebar = !fullscreenTileId && !sidebarHidden;
  const [aiVisible, setAiVisible] = useState({});
  const [aiStatuses, setAiStatuses] = useState({});
  const [activeAudioTileId, setActiveAudioTileId] = useState("");
  const [audioRequestId, setAudioRequestId] = useState(0);
  const [audioFactsByTileId, setAudioFactsByTileId] = useState({});
  const [hlsFallbacks, setHlsFallbacks] = useState({});
  const { controller: pointController } = usePtzController(ptzCameraId,
    ptzCapabilities[ptzCameraId]?.profile_token, () => showWorkspaceError(t("ptz.commandFailed")));

  function togglePtz(cameraId) {
    setPtzPointCameraId(null);
    setPtzAreaCameraId(null);
    setPtzCameraId(current => current === cameraId ? null : cameraId);
  }
  function closePtz() { setPtzPointCameraId(null); setPtzAreaCameraId(null); setPtzCameraId(null); }
  function pointMode(cameraId, active) { setPtzPointCameraId(active ? cameraId : null); setPtzAreaCameraId(null); }
  function areaMode(cameraId, active) { setPtzAreaCameraId(active ? cameraId : null); setPtzPointCameraId(null); }
  function ptzPreference(cameraId, update) {
    setPtzPreferences(current => ({ ...current, [cameraId]: { ...current[cameraId], ...update } }));
  }
  function lowLatencyUnavailable() {
    setPtzPointCameraId(null);
    setPtzAreaCameraId(null);
    setOperationToast({ id:`ptz-video-${Date.now()}`, title:t("ptz.title"),
      message:t("ptz.lowLatencyUnavailable"),tone:"warning" });
  }

  function showWorkspaceError(message) {
    setOperationToast({ id: `live-action-error-${Date.now()}`, title: message || TEXT.loadError, tone: "error" });
  }

  function isWorkspaceCurrent(ownerSession, generation) {
    return generation === workspaceGenerationRef.current && getAuthToken() === ownerSession;
  }

  async function loadCameras(ownerSession = workspaceSession, generation = workspaceGenerationRef.current) {
    if (!isWorkspaceCurrent(ownerSession, generation) || cameraLoadRef.current) return;
    const controller = new AbortController();
    cameraLoadRef.current = controller;
    try {
      const params = new URLSearchParams({ snapshot: "true" });
      if (cameraCatalogRevisionRef.current) params.set("catalog_revision", cameraCatalogRevisionRef.current);
      const data = await apiFetch("/viewer/cameras?" + params, { signal: controller.signal, cache: "no-store" });
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      const legacy = Array.isArray(data);
      if (!legacy && (!data || !Array.isArray(data.statuses) || !/^[a-f0-9]{32}$/.test(data.catalog_revision))) {
        throw new Error(TEXT.loadError);
      }
      if (!legacy && !Array.isArray(data.catalog)) {
        if (data.catalog_revision !== cameraCatalogRevisionRef.current) {
          cameraCatalogRevisionRef.current = "";
          throw new Error(TEXT.loadError);
        }
        cameraLoadErrorRef.current = "";
        setCameras((previous) => mergeLiveCameraStatuses(previous, data.statuses));
        return;
      }
      cameraLoadErrorRef.current = "";
      cameraCatalogRevisionRef.current = legacy ? "" : data.catalog_revision;
      const loaded = legacy ? data : mergeLiveCameraStatuses(data.catalog, data.statuses);
      const retained = eventCameraRef.current;
      setCameras(retained && !loaded.some(camera => String(camera.id) === String(retained.id)) ? [...loaded, retained] : loaded);
    } catch (err) {
      if (err.name === "AbortError" || !isWorkspaceCurrent(ownerSession, generation)) return;
      if (cameraLoadErrorRef.current !== (err.message || TEXT.loadError)) {
        cameraLoadErrorRef.current = err.message || TEXT.loadError;
        showWorkspaceError(cameraLoadErrorRef.current);
      }
    } finally {
      if (cameraLoadRef.current === controller) cameraLoadRef.current = null;
      if (isWorkspaceCurrent(ownerSession, generation)) setCamerasLoaded(true);
    }
  }

  async function loadWorkspaceLayout(ownerSession, generation) {
    const writer = layoutWriterRef.current;
    try {
      await writer.flush();
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      const [user, layout] = await Promise.all([
        apiFetch("/users/me"),
        apiFetch(`/users/me/workspaces/${WORKSPACE_KEY}/layout`),
      ]);
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      cacheOwnerRef.current = user?.id ?? null;
      if (eventViewRef.current) return; // Temporary event view never replaces the saved workspace.
      backendReadyRef.current = true;
      const backendTiles = Array.isArray(layout?.tiles) ? dedupeTiles(layout.tiles.map(normalizeTile)) : [];
      const backendSidebarOrder = sanitizeSidebarCameraOrder(layout?.sidebarCameraOrder);
      const backendPriority = normalizeFramePriorityCameraId(layout?.framePriorityCameraId);
      const backendMode = normalizeWorkspaceLayoutMode(layout?.layoutMode);
      const markerKey = migrationMarkerKey(user?.id);
      setSidebarCameraOrder(backendSidebarOrder);
      setLastPersistedSidebarCameraOrder(backendSidebarOrder);
      setFramePriorityCameraId(backendPriority);
      setLayoutMode(backendMode);
      lastBackendLayoutPayloadRef.current = JSON.stringify(backendPayload(backendTiles, backendSidebarOrder, backendPriority, backendMode));

      if (backendTiles.length) {
        setTiles(backendTiles);
        saveTiles(backendTiles, cacheOwnerRef.current);
        localStorage.setItem(markerKey, "1");
        return;
      }

      const localTiles = readSavedTiles(cacheOwnerRef.current);
      const shouldMigrate = !layout?.updated_at && layout?.layoutMode == null && localTiles.length && !localStorage.getItem(markerKey);
      if (shouldMigrate) {
        setTiles(localTiles);
        saveTiles(localTiles, cacheOwnerRef.current);
        const localMode = readWorkspaceLayoutMode(STORAGE_KEY, cacheOwnerRef.current);
        setLayoutMode(localMode);
        const payload = backendPayload(localTiles, backendSidebarOrder, backendPriority, localMode);
        let writeError = null;
        writer.save(payload, () => {}, (error) => { writeError = error; }, () => getAuthToken() === ownerSession);
        await writer.flush();
        if (!isWorkspaceCurrent(ownerSession, generation)) return;
        if (writeError) throw writeError;
        lastBackendLayoutPayloadRef.current = JSON.stringify(payload);
      } else {
        setTiles([]);
      }
      localStorage.setItem(markerKey, "1");
    } catch (err) {
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      backendReadyRef.current = false;
      setTiles(eventViewRef.current ? [] : readSavedTiles(cacheOwnerRef.current));
      setLayoutMode(eventViewRef.current ? "manual" : readWorkspaceLayoutMode(STORAGE_KEY, cacheOwnerRef.current));
      setSidebarCameraOrder([]);
      setLastPersistedSidebarCameraOrder([]);
      showWorkspaceError(err.message || TEXT.loadError);
    } finally {
      if (isWorkspaceCurrent(ownerSession, generation)) {
        hydratedRef.current = true;
        setWorkspaceLayoutReady(true);
      }
    }
  }

  useEffect(() => {
    const ownerSession = workspaceSession;
    const generation = ++workspaceGenerationRef.current;
    eventViewRef.current = Boolean(cameraEventId(window.location.search));
    if (cameraPreviewId(window.location.search)) eventViewRef.current = true;
    previewHandledRef.current = "";
    eventCameraRef.current = null;
    cameraCatalogRevisionRef.current = "";
    hydratedRef.current = backendReadyRef.current = false;
    cacheOwnerRef.current = null;
    lastBackendLayoutPayloadRef.current = "";
    setTiles([]); setSidebarCameraOrder([]); setLastPersistedSidebarCameraOrder([]);
    setLayoutMode("manual");
    setFramePriorityCameraId(null);
    setWorkspaceLayoutReady(false);
    setCameras([]); setCamerasLoaded(false); setActiveAudioTileId(""); setFullscreenTileId(null); setAiVisible({});
    closePtz(); setPtzPreferences({}); setPtzPositions({});
    const writer = createSerializedLayoutWriter((payload) => apiFetch(`/users/me/workspaces/${WORKSPACE_KEY}/layout`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    }), { scope: WORKSPACE_KEY, ownerSession });
    layoutWriterRef.current = writer;
    if (ownerSession) { loadWorkspaceLayout(ownerSession, generation); loadCameras(ownerSession, generation); }
    const timer = ownerSession ? setInterval(() => loadCameras(ownerSession, generation), 8000) : null;
    return () => {
      clearInterval(timer);
      cameraLoadRef.current?.abort();
      cameraLoadRef.current = null;
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
      pendingLayoutSaveRef.current?.();
      pendingLayoutSaveRef.current = null;
      workspaceGenerationRef.current += 1;
      hydratedRef.current = backendReadyRef.current = false;
      writer.dispose();
    };
  }, [workspaceSession]);

  useEffect(() => {
    if (!hydratedRef.current) return;
    if (eventViewRef.current) return;
    const ownerSession = workspaceSession;
    const generation = workspaceGenerationRef.current;
    if (!isWorkspaceCurrent(ownerSession, generation)) return;
    const writer = layoutWriterRef.current;
    writer.invalidate();
    saveTiles(tiles, cacheOwnerRef.current);
    saveWorkspaceLayoutMode(STORAGE_KEY, cacheOwnerRef.current, layoutMode);
    if (!backendReadyRef.current) return;
    if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
    const submitLayoutSave = () => {
        if (pendingLayoutSaveRef.current === submitLayoutSave) pendingLayoutSaveRef.current = null;
        if (!isWorkspaceCurrent(ownerSession, generation)) return;
        const payload = backendPayload(tiles, sidebarCameraOrder, framePriorityCameraId, layoutMode);
        const payloadText = JSON.stringify(payload);
        if (payloadText === lastBackendLayoutPayloadRef.current) return;
        writer.save(payload, (saved) => {
        const savedOrder = sanitizeSidebarCameraOrder(saved?.sidebarCameraOrder);
        setLastPersistedSidebarCameraOrder(savedOrder);
        setSidebarCameraOrder(savedOrder);
        const savedPriority = normalizeFramePriorityCameraId(saved?.framePriorityCameraId);
        lastBackendLayoutPayloadRef.current = JSON.stringify(backendPayload(saved?.tiles || tiles, savedOrder, savedPriority,
          normalizeWorkspaceLayoutMode(saved?.layoutMode ?? layoutMode)));
        }, (err) => {
        showWorkspaceError(err.message || TEXT.loadError);
        }, () => getAuthToken() === ownerSession);
    };
    pendingLayoutSaveRef.current = submitLayoutSave;
    saveTimerRef.current = setTimeout(submitLayoutSave, 500);
  }, [tiles, sidebarCameraOrder, lastPersistedSidebarCameraOrder, workspaceSession, framePriorityCameraId, layoutMode]);

  const cameraMap = useMemo(() => {
    const map = new Map();
    cameras.forEach((camera) => map.set(String(camera.id), camera));
    return map;
  }, [cameras]);

  const visibleTiles = useMemo(() => {
    if (!camerasLoaded) return tiles;
    return visibleWorkspaceTiles(tiles, cameras);
  }, [tiles, cameras, camerasLoaded]);

  const frameLayoutKey = JSON.stringify([framePriorityCameraId, visibleTiles.map(tile => {
    const camera = cameraMap.get(String(tile.cameraId)), stream = displayedStream(tile, camera);
    return [tile.id, tile.cameraId, stream, savedFrameRatio(camera, stream)];
  })]);
  const workspaceLayout = useWorkspaceFrameLayout({
    ready: workspaceLayoutReady && camerasLoaded, session: workspaceSession,
    mode: layoutMode, setMode: setLayoutMode, tiles, workspaceRef, readRequest: readFrameRequest, inputKey: frameLayoutKey,
    attributes: FRAME_ATTRIBUTES, setTiles, visibleTiles, selectVisible: activeLayoutTiles,
    tileBarSelector: ".liveWorkspaceTile:not(.fullscreen) .liveWorkspaceTileBar",
    notify: reason => setOperationToast(workspaceLayoutNotice(t, reason)),
  });

  useEffect(() => {
    if (!activeAudioTileId) return;
    if (!visibleTiles.some((tile) => tile.id === activeAudioTileId)) {
      setActiveAudioTileId("");
    }
  }, [activeAudioTileId, visibleTiles]);

  const orderedCameras = useMemo(
    () => mergeSidebarCameraOrder(cameras, sidebarCameraOrder),
    [cameras, sidebarCameraOrder]
  );

  function activeLayoutTiles(source) {
    return camerasLoaded ? visibleWorkspaceTiles(source, cameras) : dedupeTiles(source);
  }

  function workspaceBounds() {
    return workspaceRef.current?.getBoundingClientRect() || null;
  }

  function addTile(cameraId, stream, clientX, clientY) {
    if (!hydratedRef.current) return;
    const bounds = workspaceBounds();
    if (!bounds) return;
    const normalizedCameraId = String(cameraId || "");
    const camera = cameraMap.get(normalizedCameraId);
    const streams = detectStreams(camera);
    const selectedStream = streams.some((item) => item.key === stream)
      ? stream
      : defaultStream(camera);

    const minWPct = MIN_TILE_W / Math.max(bounds.width, 1);
    const minHPct = MIN_TILE_H / Math.max(bounds.height, 1);
    const wPct = clamp(DEFAULT_W_PCT, minWPct, 0.9);
    const hPct = clamp(DEFAULT_H_PCT, minHPct, 0.9);
    const xPct = clamp((clientX - bounds.left) / bounds.width - wPct / 2, 0, 1 - wPct);
    const yPct = clamp((clientY - bounds.top) / bounds.height - 0.03, 0, 1 - hPct);

    if (tiles.some(tile => String(tile.cameraId) === normalizedCameraId)) {
      setOperationToast({ id: `live-duplicate-${Date.now()}`, title: TEXT.duplicate, tone: "info" });
      return;
    }
    workspaceLayout.add([{ id: `${cameraId}-${selectedStream}-${Date.now()}`, cameraId: normalizedCameraId,
      stream: selectedStream, xPct, yPct, wPct, hPct, z: nextZIndex(tiles) }]);
  }

  function addTileFromSidebar(cameraId, stream) {
    const bounds = workspaceBounds();
    if (!bounds) return;
    const activeCount = activeLayoutTiles(tiles).length;
    const offset = Math.min(activeCount * 28, Math.max(bounds.width * 0.18, 1));
    addTile(cameraId, stream, bounds.left + bounds.width / 2 + offset, bounds.top + bounds.height * 0.42 + offset / 2);
  }

  function openSingleCamera(cameraId, prefix) {
      const camera = cameraMap.get(String(cameraId));
      if (!camera) { showWorkspaceError(t("cameraEvents.errors.event_camera_not_available")); return; }
      const tile = { id: `${prefix}-${cameraId}-${Date.now()}`, cameraId: String(cameraId), stream: defaultStream(camera),
        xPct: .06, yPct: .06, wPct: .85, hPct: .85, z: nextZIndex(tiles) };
      eventViewRef.current = true;
      // Switching to an event from an already open Live page is temporary too.
      // Cancel a pending ordinary-layout save before replacing its visible tiles.
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
      pendingLayoutSaveRef.current = null;
      layoutWriterRef.current?.invalidate();
      setFullscreenTileId(null);
      closePtz();
      workspaceLayout.cancel();
      setLayoutMode("frames");
      setTiles([tile]);
  }

  useCameraEventHandoff({ ready: workspaceLayoutReady && camerasLoaded, mode: "live",
    onError: error => showWorkspaceError(t(`cameraEvents.errors.${eventErrorKey(error)}`)),
    onTarget: target => openSingleCamera(target.camera_id, "event"),
  });

  useEffect(() => {
    if (!workspaceLayoutReady || !camerasLoaded || !workspaceSession) return;
    const cameraId = cameraPreviewId(window.location.search);
    if (!cameraId || previewHandledRef.current === `${workspaceSession}:${cameraId}`) return;
    previewHandledRef.current = `${workspaceSession}:${cameraId}`;
    openSingleCamera(cameraId, "preview");
  }, [workspaceLayoutReady, camerasLoaded, workspaceSession, cameraMap]);

  function updateTile(tileId, patch) {
    if (patch?.stream) {
      setAudioFactsByTileId((prev) => ({ ...prev, [tileId]: defaultAudioFact() }));
    }
    setTiles((prev) =>
      dedupeTiles(prev.map((tile) => (tile.id === tileId ? normalizeTile({ ...tile, ...patch }) : tile)))
    );
  }

  function removeTile(tileId) {
    workspaceLayout.cancel();
    const removed = tiles.find(tile => tile.id === tileId);
    if (removed && String(removed.cameraId) === String(ptzCameraId)
      && !tiles.some(tile => tile.id !== tileId && String(tile.cameraId) === String(removed.cameraId))) closePtz();
    setPtzPositions(previous => {
      const next = { ...previous };
      delete next[tileId];
      return next;
    });
    setFullscreenTileId((current) => (current === tileId ? null : current));
    setActiveAudioTileId((current) => (current === tileId ? "" : current));
    setAudioFactsByTileId((prev) => {
      if (!Object.prototype.hasOwnProperty.call(prev, tileId)) return prev;
      const next = { ...prev };
      delete next[tileId];
      return next;
    });
    setTiles((prev) => prev.filter((tile) => tile.id !== tileId));
  }

  function removeAllTiles() {
    workspaceLayout.cancel();
    closePtz();
    setPtzPositions({});
    setFullscreenTileId(null);
    setActiveAudioTileId("");
    setAudioFactsByTileId({});
    setDragState(null);
    setResizeState(null);
    setTiles([]);
  }

  function handleAudioStatusChange(tileId, fact) {
    setAudioFactsByTileId((prev) => ({ ...prev, [tileId]: { ...defaultAudioFact(), ...(fact || {}) } }));
  }

  function toggleTileAudio(tileId) {
    const fact = audioFactsByTileId[tileId] || defaultAudioFact();
    if (fact.audioDisabledByConfig || !fact.audioAvailable) return;
    setActiveAudioTileId((current) => (current === tileId ? "" : tileId));
    setAudioRequestId((value) => value + 1);
  }

  function audioButtonState(tileId) {
    const fact = audioFactsByTileId[tileId] || defaultAudioFact();
    const active = activeAudioTileId === tileId && fact.audioAvailable && !fact.audioDisabledByConfig;
    const disabled = fact.audioDisabledByConfig || !fact.audioAvailable;
    const title = active
      ? TEXT.audioOff
      : fact.audioDisabledByConfig
      ? TEXT.audioDisabled
      : fact.audioAvailable
      ? TEXT.audioOn
      : TEXT.audioUnavailable;
    return { fact, active, disabled, title };
  }

  function bringToFront(tileId) {
    setTiles((prev) => {
      const current = prev.find((tile) => tile.id === tileId);
      if (!current) return prev;
      const z = nextZIndex(prev);
      if (Number(current.z || 2) === z - 1) return prev;
      return prev.map((tile) => (tile.id === tileId ? { ...tile, z } : tile));
    });
  }

  function autoLayoutTiles() {
    workspaceLayout.grid();
  }

  function readFrameRequest(element, nextTiles) {
    const bounds = frameWorkspaceBounds(element);
    const bar = element.querySelector('.liveWorkspaceTile:not(.fullscreen) .liveWorkspaceTileBar');
    const headerHeight = bar?.getBoundingClientRect().height || 34;
    const measuredFrames = new Map();
    for (const tile of visibleTiles) {
      const player = tileVideoRefs.current.get(tile.id)?.querySelector("[data-live-frame-size]");
      const [cameraId, stream, size] = (player?.getAttribute("data-live-frame-size") || "").split(":");
      if (!size) continue;
      const [width, height] = size.split("x").map(Number);
      measuredFrames.set(tile.id, { cameraId, stream, width, height });
    }
    const views = nextTiles.map(tile => ({ ...tile, stream: displayedStream(tile, cameraMap.get(String(tile.cameraId))) }));
    // The persisted layout contract accepts footprints of at least 5%.
    return makeFrameRequest(views, cameraMap, bounds, { headerHeight, measuredFrames, framePriorityCameraId,
      minimumWidth: 0.05 * bounds.width, minimumHeight: 0.05 * bounds.height, preferredMinimumWidth: MIN_TILE_W });
  }

  function alignFrames() {
    workspaceLayout.frames();
  }

  function toggleFramePriority(cameraId) {
    const id = String(cameraId);
    setFramePriorityCameraId(current => current === id ? null : id);
  }

  function addAllCameras() {
    const z = nextZIndex(tiles);
    workspaceLayout.add(orderedCameras.map((camera, idx) => normalizeTile({
      id: `${camera.id}-${defaultStream(camera)}-${Date.now()}-${idx}`,
      cameraId: String(camera.id), stream: defaultStream(camera),
      xPct: 0, yPct: 0, wPct: DEFAULT_W_PCT, hPct: DEFAULT_H_PCT, z: z + idx,
    })), { all: true });
  }

  function handleDrop(event) {
    event.preventDefault();
    const cameraId = event.dataTransfer.getData(LIVE_CAMERA_DROP_MIME);
    const camera = cameraMap.get(String(cameraId || ""));
    const stream = event.dataTransfer.getData(LIVE_CAMERA_STREAM_DROP_MIME) || defaultStream(camera);
    if (cameraId) addTile(cameraId, stream, event.clientX, event.clientY);
    setDraggedSidebarCameraId("");
    setSidebarDropTargetCameraId("");
  }

  const { sidebarCameraHandlers, sidebarCameraHandleKeyDown } = createSidebarCameraDrag({
    gestureRef: sidebarGestureRef,
    isReady: () => hydratedRef.current,
    orderedCameras,
    workspaceBounds,
    cameraLabel: TEXT.camera,
    setSidebarCameraOrder,
    setDraggedSidebarCameraId,
    setSidebarDropTargetCameraId,
    setSidebarPointerDragMode,
    setSidebarDragPreview,
    addToWorkspace: addTile,
    addFromSidebar: addTileFromSidebar,
  });
  useEffect(() => {
    const gesture = sidebarGestureRef.current;
    setDraggedSidebarCameraId(""); setSidebarDropTargetCameraId("");
    setSidebarPointerDragMode(""); setSidebarDragPreview(null);
    return () => disposeSidebarCameraDrag(gesture);
  }, [workspaceSession]);

  async function enterSystemFullscreen() {
    tileFullscreenReturnStateRef.current = null;
    setIsSystemFullscreen(true);
    setIsSidebarCollapsed(false);
    try {
      await shellRef.current?.requestFullscreen?.();
    } catch (_) {}
  }

  async function exitSystemFullscreen() {
    tileFullscreenReturnStateRef.current = null;
    setIsSystemFullscreen(false);
    setIsSidebarCollapsed(false);
    if (document.fullscreenElement) {
      try {
        await document.exitFullscreen?.();
      } catch (_) {}
    }
  }

  async function enterTileFullscreen(tileId) {
    rememberColumnScroll();
    const returnState = { isSystemFullscreen, isSidebarCollapsed };
    tileFullscreenReturnStateRef.current = returnState;
    if (!returnState.isSystemFullscreen) setIsSystemFullscreen(false);
    setFullscreenTileId(tileId);
    const fullscreenEl = tileVideoRefs.current.get(tileId) || tileRefs.current.get(tileId);
    if (!fullscreenEl || document.fullscreenElement === fullscreenEl) return;
    try {
      await fullscreenEl.requestFullscreen?.();
    } catch (_) {
      tileFullscreenReturnStateRef.current = null;
      setIsSystemFullscreen(returnState.isSystemFullscreen);
      setIsSidebarCollapsed(returnState.isSidebarCollapsed);
    }
  }

  async function exitTileFullscreen() {
    setFullscreenTileId(null);
    if (document.fullscreenElement && document.fullscreenElement !== shellRef.current) {
      try {
        await document.exitFullscreen?.();
      } catch (_) {}
    }
  }

  async function toggleTileFullscreen(tileId) {
    if (fullscreenTileId === tileId) {
      await exitTileFullscreen();
    } else {
      await enterTileFullscreen(tileId);
    }
  }

  function handleTileSurfaceTap(tileId, point) {
    const now = Date.now();
    const previous = lastTileTapRef.current;
    if (
      previous?.tileId === tileId &&
      now - previous.time <= DOUBLE_TAP_MS &&
      pointerDistance(previous.point, point) <= DOUBLE_TAP_DISTANCE_PX
    ) {
      lastTileTapRef.current = null;
      toggleTileFullscreen(tileId);
      return;
    }
    lastTileTapRef.current = { tileId, time: now, point };
  }

  function handleTileSurfacePointerUp(event, tileId) {
    if (event.target?.closest?.("[data-ptz-controls], [data-ptz-point-surface], [data-live-fullscreen-stream-switch], [data-live-ai]")) return;
    if (event.target?.closest?.("button, select, input, textarea, a")) return;
    if (dragState || resizeState) return;
    if (event.pointerType === "mouse" || event.pointerType === "touch") return;
    event.stopPropagation();
    handleTileSurfaceTap(tileId, { x: event.clientX, y: event.clientY });
  }

  function startMove(event, tile) {
    if (fullscreenTileId || columnGrid) return;
    if (event.button !== 0) return;
    if (event.target?.closest?.("[data-live-tile-video-id], button, select, input, textarea, a")) return;
    const bounds = workspaceBounds();
    if (!bounds) return;

    event.preventDefault();
    event.currentTarget?.setPointerCapture?.(event.pointerId);
    bringToFront(tile.id);
    setDragState({
      id: tile.id,
      startX: event.clientX,
      startY: event.clientY,
      tileX: tile.xPct,
      tileY: tile.yPct,
      tileW: tile.wPct,
      tileH: tile.hPct,
      workspaceW: bounds.width,
      workspaceH: bounds.height,
    });
  }

  function startResize(event, tile, corner = "bottom-right") {
    if (fullscreenTileId || columnGrid) return;
    if (event.button !== 0) return;
    const bounds = workspaceBounds();
    if (!bounds) return;

    event.preventDefault();
    event.stopPropagation();
    event.currentTarget?.setPointerCapture?.(event.pointerId);
    bringToFront(tile.id);
    setResizeState({
      id: tile.id,
      startX: event.clientX,
      startY: event.clientY,
      tileX: tile.xPct,
      tileY: tile.yPct,
      tileW: tile.wPct,
      tileH: tile.hPct,
      workspaceW: bounds.width,
      workspaceH: bounds.height,
      minWPct: MIN_TILE_W / Math.max(bounds.width, 1),
      minHPct: MIN_TILE_H / Math.max(bounds.height, 1),
      corner,
    });
  }

  useEffect(() => {
    document.body.classList.toggle("liveSystemFullscreenBody", isSystemFullscreen);
    return () => document.body.classList.remove("liveSystemFullscreenBody");
  }, [isSystemFullscreen]);

  useEffect(() => {
    function handleFullscreenChange() {
      if (document.fullscreenElement === shellRef.current) {
        tileFullscreenReturnStateRef.current = null;
        setIsSystemFullscreen(true);
        setFullscreenTileId(null);
        return;
      }
      if (document.fullscreenElement) {
        const tileId =
          document.fullscreenElement.getAttribute("data-live-tile-video-id") ||
          document.fullscreenElement.getAttribute("data-live-tile-id");
        if (tileId) {
          if (!tileFullscreenReturnStateRef.current?.isSystemFullscreen) setIsSystemFullscreen(false);
          setFullscreenTileId(tileId);
          return;
        }
      }
      const returnState = tileFullscreenReturnStateRef.current;
      tileFullscreenReturnStateRef.current = null;
      setIsSystemFullscreen(Boolean(returnState?.isSystemFullscreen));
      setIsSidebarCollapsed(returnState?.isSystemFullscreen ? returnState.isSidebarCollapsed : false);
      setFullscreenTileId(null);
    }

    document.addEventListener("fullscreenchange", handleFullscreenChange);
    return () => document.removeEventListener("fullscreenchange", handleFullscreenChange);
  }, []);

  useEffect(() => {
    function handleKeyDown(event) {
      if (event.key !== "Escape") return;
      if (fullscreenTileId) {
        event.preventDefault();
        void exitTileFullscreen();
        return;
      }
      if (isSystemFullscreen) void exitSystemFullscreen();
    }
    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [isSystemFullscreen, fullscreenTileId]);

  useEffect(() => {
    if (!dragState) return undefined;

    function onMove(event) {
      if (event.pointerType === "mouse" && event.buttons === 0) {
        setDragState(null);
        return;
      }
      const nextX = clamp(
        dragState.tileX + (event.clientX - dragState.startX) / dragState.workspaceW,
        0,
        1 - dragState.tileW
      );
      const nextY = clamp(
        dragState.tileY + (event.clientY - dragState.startY) / dragState.workspaceH,
        0,
        1 - dragState.tileH
      );
      workspaceLayout.cancel();
      setLayoutMode("manual");
      updateTile(dragState.id, { xPct: nextX, yPct: nextY });
    }

    function onUp() {
      setDragState(null);
    }

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp, { once: true });
    window.addEventListener("pointercancel", onUp, { once: true });
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
  }, [dragState]);

  useEffect(() => {
    if (!resizeState) return undefined;

    function onMove(event) {
      workspaceLayout.cancel();
      setLayoutMode("manual");
      updateTile(resizeState.id, resizeWorkspaceTile(null, resizeState, event));
    }

    function onUp() {
      setResizeState(null);
    }

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp, { once: true });
    window.addEventListener("pointercancel", onUp, { once: true });
    return () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
    };
  }, [resizeState]);

  return (
    <Layout className="liveWorkspaceLayout">
      <div
        ref={shellRef}
        className={`liveWorkspaceShell ${isSystemFullscreen ? "systemFullscreen" : ""} ${isSidebarCollapsed ? "sidebarCollapsed" : "sidebarOpen"}`}
        data-live-fullscreen-active={isSystemFullscreen ? "true" : "false"}
        data-live-sidebar-collapsed={isSidebarCollapsed ? "true" : "false"}
        data-live-sidebar-order={orderedCameras.map((camera) => String(camera.id)).join(",")}
        data-workspace-layout-mode={layoutMode}
      >
        <OperationToast toast={operationToast} onClose={() => setOperationToast(null)} />
        <WorkspaceGridChoice choice={workspaceLayout.choice} dismiss={workspaceLayout.dismiss} />
        {isSystemFullscreen ? (
          <button
            type="button"
            className="liveWorkspaceSidebarTab"
            title={isSidebarCollapsed ? TEXT.expandSidebar : TEXT.collapseSidebar}
            aria-label={isSidebarCollapsed ? TEXT.expandSidebar : TEXT.collapseSidebar}
            onClick={() => setIsSidebarCollapsed((value) => !value)}
          >
            {isSidebarCollapsed ? "\u203a" : "\u2039"}
          </button>
        ) : null}
        {isSystemFullscreen ? (
          <button
            type="button"
            className="liveWorkspaceFullscreenExitButton"
            onClick={exitSystemFullscreen}
            title={TEXT.exitFullscreen}
            aria-label={TEXT.exitFullscreen}
          >
            {"\u2715"}
          </button>
        ) : null}
        {sidebarDragPreview ? (
          <div
            className={`liveWorkspaceSidebarDragGhost ${sidebarDragPreview.mode}`}
            style={{ left: sidebarDragPreview.x, top: sidebarDragPreview.y }}
            aria-hidden="true"
          >
            <div className="liveWorkspaceSidebarDragGhostName">{sidebarDragPreview.label}</div>
            {sidebarDragPreview.meta ? <div className="liveWorkspaceSidebarDragGhostMeta">{sidebarDragPreview.meta}</div> : null}
          </div>
        ) : null}
        <aside className="liveWorkspaceCameraPanel" data-sidebar-camera-panel aria-hidden={sidebarHidden}>
          <div className="liveWorkspacePanelHeader workspaceGridHeader">
            <div className="liveWorkspacePanelTitle">{TEXT.cameras}</div>
            <WorkspaceColumnButtons mode={layoutMode} onSelect={workspaceLayout.grid}
              buttonClass="liveWorkspaceAlignButton" disabled={!workspaceLayoutReady || !visibleTiles.length} />
          </div>
          <div className="liveWorkspacePanelActions">
              <button
                type="button"
                className="liveWorkspaceAlignButton"
                onClick={addAllCameras}
                disabled={!workspaceLayoutReady || !cameras.length}
                title={t("liveWorkspace.addAll")}
                aria-label={t("liveWorkspace.addAll")}
                data-workspace-action="add-all"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="6" height="6" rx="1" /><rect x="15" y="3" width="6" height="6" rx="1" /><rect x="3" y="15" width="6" height="6" rx="1" /><path d="M18 14v8M14 18h8" /></svg>
              </button>
              <button
                type="button"
                className="liveWorkspaceAlignButton"
                onClick={removeAllTiles}
                disabled={!workspaceLayoutReady || !tiles.length}
                title={t("liveWorkspace.removeAll")}
                aria-label={t("liveWorkspace.removeAll")}
                data-workspace-action="remove-all"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d="m6 6 12 12M18 6 6 18" /></svg>
              </button>
              <button
                type="button"
                className="liveWorkspaceAlignButton"
                onClick={autoLayoutTiles}
                disabled={!workspaceLayoutReady || !tiles.length}
                title={t("liveWorkspace.alignTiles")}
                aria-label={t("liveWorkspace.alignTiles")}
                data-workspace-align-button="grid-2x2"
                aria-pressed={isWorkspaceGridMode(layoutMode)}
              >
                <AlignGridIcon />
              </button>
              <button
                type="button"
                className="liveWorkspaceAlignButton liveWorkspaceFrameAlignButton"
                onClick={alignFrames}
                disabled={!workspaceLayoutReady || !visibleTiles.length}
                aria-pressed={frameLayoutActive}
                title={t("liveWorkspace.fitFrames")}
                aria-label={t("liveWorkspace.fitFrames")}
                data-workspace-align-button="frames"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="11" height="7" rx="1" /><rect x="10" y="14" width="11" height="6" rx="1" /><path d="M3 15v5h4M17 5h4v6" /></svg>
              </button>
              <button
                type="button"
                className="liveWorkspaceAlignButton liveWorkspaceFullscreenButton"
                onClick={isSystemFullscreen ? exitSystemFullscreen : enterSystemFullscreen}
                title={isSystemFullscreen ? TEXT.exitFullscreen : TEXT.enterFullscreen}
                aria-label={isSystemFullscreen ? TEXT.exitFullscreen : TEXT.enterFullscreen}
                data-workspace-action="fullscreen"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d={isSystemFullscreen ? "M3 8h5V3m8 0v5h5M3 16h5v5m8 0v-5h5" : "M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"} /></svg>
              </button>
          </div>

          <div className="liveWorkspaceCameraList" data-sidebar-camera-list data-sidebar-previewing={Boolean(sidebarDragPreview)}>
            {orderedCameras.map((camera) => {
              const streams = detectStreams(camera);
              const initialStream = defaultStream(camera);

              return (
                (() => {
                  const dropParts = sidebarDropParts(sidebarDropTargetCameraId);
                  const isDropTarget = dropParts.cameraId === String(camera.id);
                  return (
                <div
                  key={camera.id}
                  className={`liveWorkspaceCameraItem ${draggedSidebarCameraId === String(camera.id) ? "isReorderDragging" : ""}`}
                  style={{ "--sidebar-insertion-offset": `${sidebarDragPreview?.offsets?.[String(camera.id)] ?? 0}px` }}
                  tabIndex={0} role="group" aria-label={camera.name} aria-keyshortcuts="ArrowUp ArrowDown"
                  data-sidebar-camera-row={String(camera.id)}
                  data-touch-add-path="double-tap-card"
                  data-sidebar-reorder-dragging={draggedSidebarCameraId === String(camera.id) ? "true" : "false"}
                  data-sidebar-reorder-drop-target={isDropTarget ? "true" : "false"}
                  data-sidebar-reorder-drop-position={isDropTarget ? dropParts.position : ""}
                  data-sidebar-pointer-drag-mode={draggedSidebarCameraId === String(camera.id) ? sidebarPointerDragMode : ""}
                  {...sidebarCameraHandlers(camera, initialStream)}
                >
                  <div className="liveWorkspaceCameraIdentity">
                    <div className="liveWorkspaceCameraName">{camera.name}</div>
                    {ptzInSidebar ? <CameraPtzBadge camera={camera} capability={ptzCapabilities[camera.id]}
                      expanded={ptzCameraId === camera.id} controls={`live-ptz-${camera.id}`}
                      onClick={() => togglePtz(camera.id)} /> : null}
                  </div>
                  <button type="button" className="workspaceSidebarDragHandle" data-sidebar-drag-handle="true" title="Перетащить камеру" aria-label={`Перетащить камеру: ${camera.name}`} onKeyDown={(event) => sidebarCameraHandleKeyDown(event, camera.id)}>⠿</button>
                  <div className="liveWorkspaceCameraMeta">
                    <span className="liveWorkspaceCameraEndpoint">{camera.host}:{camera.port}</span>
                    <span className="liveWorkspaceStreamInfo" aria-label="Streams">
                      <span className={`liveWorkspaceStreamText ${camera.rtsp_main_url ? "" : "empty"}`}>Main</span>
                      <span className="liveWorkspaceStreamPipe" aria-hidden="true">|</span>
                      <span className={`liveWorkspaceStreamText ${camera.rtsp_sub_url ? "" : "empty"}`}>Sub</span>
                    </span>
                  </div>
                  {ptzCameraId === camera.id && ptzInSidebar
                    && ptzCapabilities[camera.id]?.supported ? <div className="liveSidebarPtz" id={`live-ptz-${camera.id}`}>
                      <CameraPtzControls camera={camera} capability={ptzCapabilities[camera.id]}
                        speed={ptzPreferences[camera.id]?.speed} onSpeedChange={speed => ptzPreference(camera.id, { speed })}
                        pointActive={ptzPointCameraId === camera.id} onPointModeChange={active => pointMode(camera.id, active)}
                        areaZoomActive={ptzAreaCameraId === camera.id} onAreaZoomModeChange={active => areaMode(camera.id, active)}
                        onClose={closePtz} />
                    </div> : null}
                </div>
                  );
                })()
              );
            })}
          </div>
        </aside>

        <section
          ref={workspaceRef}
          className={`liveWorkspaceCanvas ${dragState || resizeState ? "isEditing" : ""}`}
          data-workspace-scroll-columns={columnGrid || undefined}
          onDragOver={(event) => {
            event.preventDefault();
            event.dataTransfer.dropEffect = event.dataTransfer.types.includes(LIVE_CAMERA_DROP_MIME) ? "copy" : "none";
          }}
          onDrop={handleDrop}
        >
          <OperatorProblemBanners domains={["live"]} limit={3} className="liveWorkspaceProblemAnchor" />
          {!visibleTiles.length ? (
            <div className="liveWorkspaceEmpty">
              <div className="liveWorkspaceEmptyTitle">{TEXT.empty}</div>
            </div>
          ) : null}

          {visibleTiles.map((tile) => {
            const camera = cameraMap.get(String(tile.cameraId));
            const tileFullscreen = fullscreenTileId === tile.id;
            const ptzOpen = camera?.id === ptzCameraId;
            // Hiding the camera list moves the opened panel, not its tile-header button.
            const ptzPanelOverVideo = ptzOpen && (tileFullscreen || (!fullscreenTileId && sidebarHidden));
            const streams = detectStreams(camera);
            const stream = displayedStream(tile, camera, streams);
            const audioState = audioButtonState(tile.id);
            const overlay = camera?.ai_overlay?.shapes?.length ? camera.ai_overlay : null;
            const showContours = Boolean(overlay && aiVisible[camera.id]);
            const aiStatus = aiStatuses[camera?.id]?.stream === stream ? aiStatuses[camera.id].state : "waiting";
            const aiReason = showContours && aiLiveStatusCopy(locale, aiStatus);
            const aiLabel = aiLiveCopy(locale) + (aiReason ? ` — ${aiReason}` : "");
            const aiButton = overlay ? <button type="button" className="liveWorkspaceIconButton liveAiButton"
              data-live-ai="true" data-live-ai-status={showContours ? aiStatus : "off"} title={aiLabel}
              aria-label={aiLabel} aria-pressed={showContours}
              onPointerDown={event => event.stopPropagation()}
              onClick={() => {
                setAiStatuses(value => ({ ...value, [camera.id]: { stream, state: "waiting" } }));
                setAiVisible(value => ({ ...value, [camera.id]: !value[camera.id] }));
              }}>AI</button> : null;

            return (
              <Fragment key={tile.id}>
              {columnGrid && tileFullscreen ? <div className="workspaceColumnGridSpacer" aria-hidden="true" /> : null}
              <div
                ref={(node) => {
                  if (node) tileRefs.current.set(tile.id, node);
                  else tileRefs.current.delete(tile.id);
                }}
                data-live-tile-id={tile.id}
                className={`liveWorkspaceTile ${audioState.active ? "audioActive" : ""} ${fullscreenTileId === tile.id ? "fullscreen" : ""}`}
                data-active-audio-tile={audioState.active ? "true" : "false"}
                data-live-tile-fullscreen={fullscreenTileId === tile.id ? "true" : "false"}
                data-audio-available={audioState.fact.audioAvailable ? "true" : "false"}
                data-audio-disabled-by-config={audioState.fact.audioDisabledByConfig ? "true" : "false"}
                data-audio-reason={audioState.fact.audioReason || "unknown"}
                style={tileFullscreen ? { zIndex: 4000 } : columnGrid ? undefined : {
                  left: `${tile.xPct * 100}%`, top: `${tile.yPct * 100}%`,
                  width: `${tile.wPct * 100}%`, height: `${tile.hPct * 100}%`, zIndex: tile.z || 2,
                }}
                onPointerDown={(event) => startMove(event, tile)}
                onPointerUpCapture={(event) => handleTileSurfacePointerUp(event, tile.id)}
                onDoubleClickCapture={(event) => {
                  if (event.target?.closest?.("button, select, input, textarea, a, [data-video-zoom-surface], [data-ptz-point-surface], [data-live-fullscreen-stream-switch]")) return;
                  event.stopPropagation();
                  toggleTileFullscreen(tile.id);
                }}
              >
                <div className="liveWorkspaceTileBar">
                  <div className="liveWorkspaceTileTitle">
                    <div className="workspaceFrameName">
                      {frameLayoutActive && !eventViewRef.current && <FramePriorityButton
                        name={camera?.name || TEXT.camera}
                        selected={framePriorityCameraId === String(tile.cameraId)}
                        onToggle={() => toggleFramePriority(tile.cameraId)}
                        t={t}
                      />}
                      <span className="liveWorkspaceCameraName">{camera?.name || TEXT.camera}</span>
                    </div>
                    {hlsFallbacks[tile.id] === `${camera?.id}:${tile.stream}` ? <span className="liveHlsFallback"
                      title={onlineCopy.fallback} role="status">{onlineCopy.fallback}</span> : null}
                  </div>
                  <div className="liveWorkspaceTileActions">
                    {camera && !fullscreenTileId ? <CameraPtzBadge camera={camera} capability={ptzCapabilities[camera.id]}
                      expanded={ptzOpen}
                      controls={ptzOpen ? `live-ptz-${camera.id}` : undefined}
                      onClick={() => togglePtz(camera.id)} /> : null}
                    {aiButton}
                    <button
                      type="button"
                      className={`liveWorkspaceIconButton liveWorkspaceAudioButton ${audioState.active ? "isActive" : ""}`}
                      title={audioState.title}
                      aria-label={audioState.title}
                      aria-pressed={audioState.active ? "true" : "false"}
                      disabled={audioState.disabled}
                      data-live-audio-button="true"
                      data-audio-state={audioState.active ? "active" : audioState.disabled ? "unavailable" : "available"}
                      onPointerDown={(event) => event.stopPropagation()}
                      onClick={() => toggleTileAudio(tile.id)}
                    >
                      <LiveAudioIcon />
                    </button>
                    <select
                      className="liveWorkspaceTileSelect"
                      value={stream}
                      onPointerDown={(event) => event.stopPropagation()}
                      onChange={(event) => updateTile(tile.id, { stream: event.target.value })}
                    >
                      {streams.map((item) => (
                        <option key={item.key} value={item.key}>{item.label}</option>
                      ))}
                    </select>
                    <button
                      type="button"
                      className="liveWorkspaceIconButton"
                      title={TEXT.close}
                      aria-label={TEXT.close}
                      onPointerDown={(event) => event.stopPropagation()}
                      onClick={() => removeTile(tile.id)}
                    >
                      {"\u00d7"}
                    </button>
                  </div>
                </div>

                <div
                  ref={(node) => {
                    if (node) tileVideoRefs.current.set(tile.id, node);
                    else tileVideoRefs.current.delete(tile.id);
                  }}
                  className="liveWorkspaceTileVideo"
                  data-live-tile-video-id={tile.id}
                  onPointerUp={(event) => handleTileSurfacePointerUp(event, tile.id)}
                >
                  {camera ? (
                    <TilePlayer
                      cameraId={camera.id}
                      stream={stream}
                      standby={!audioState.active && !ptzOpen && (backgrounded || Boolean(fullscreenTileId && !tileFullscreen))}
                      fitVideoFrame
                      aiOverlay={showContours ? overlay : null}
                      onAiStatus={state => setAiStatuses(value =>
                        value[camera.id]?.stream === stream && value[camera.id]?.state === state ? value
                          : { ...value, [camera.id]: { stream, state } })}
                      lowLatency={ptzCameraId === camera.id}
                      onTransportFallback={(active) => setHlsFallbacks(current => {
                        const next = active ? `${camera.id}:${tile.stream}` : null;
                        return current[tile.id] === next ? current : { ...current, [tile.id]: next };
                      })}
                      pointActive={ptzCameraId === camera.id && ptzPointCameraId === camera.id && ptzCapabilities[camera.id]?.can_point}
                      onPoint={point => pointController.point(point)}
                      areaZoomActive={ptzCameraId === camera.id && ptzAreaCameraId === camera.id && ptzCapabilities[camera.id]?.can_area_zoom}
                      onAreaZoom={rectangle => pointController.areaZoom(rectangle)}
                      onPtzAimCancel={() => pointController.stop()}
                      onLowLatencyUnavailable={lowLatencyUnavailable}
                      audioEnabled={audioState.active}
                      audioRequestId={audioRequestId}
                      onAudioStatusChange={(fact) => handleAudioStatusChange(tile.id, fact)}
                      onAudioPlaybackBlocked={() => {
                        setActiveAudioTileId((current) => (current === tile.id ? "" : current));
                        setOperationToast({
                          id: `live-audio-blocked-${Date.now()}`,
                          title: TEXT.audioBlocked,
                          tone: "warning",
                        });
                      }}
                      onDesktopDoubleClick={() => toggleTileFullscreen(tile.id)}
                      onTouchDoubleTap={() => toggleTileFullscreen(tile.id)}
                    />
                  ) : (
                    <div className="liveWorkspaceMissing">{TEXT.unavailable}</div>
                  )}
                  {camera && fullscreenTileId === tile.id ? (
                    <div
                      className="liveFullscreenStreamSwitch"
                      data-live-fullscreen-stream-switch="true"
                      role="group"
                      aria-label={t("cameras.liveStream")}
                      onPointerDown={(event) => event.stopPropagation()}
                      onDoubleClick={(event) => event.stopPropagation()}
                    >
                      {aiButton}
                      <button
                        type="button"
                        className={`liveWorkspaceAudioButton ${audioState.active ? "isActive" : ""}`}
                        title={audioState.title}
                        aria-label={audioState.title}
                        aria-pressed={audioState.active ? "true" : "false"}
                        disabled={audioState.disabled}
                        data-live-fullscreen-audio-button="true"
                        data-audio-state={audioState.active ? "active" : audioState.disabled ? "unavailable" : "available"}
                        onClick={() => toggleTileAudio(tile.id)}
                      >
                        <LiveAudioIcon />
                      </button>
                      {streams.length > 1 ? streams.map((item) => (
                        <button
                          key={item.key}
                          type="button"
                          aria-pressed={stream === item.key}
                          onClick={() => {
                            if (stream !== item.key) updateTile(tile.id, { stream: item.key });
                          }}
                        >
                          {item.label}
                        </button>
                      )) : null}
                    </div>
                  ) : null}
                  {camera && (tileFullscreen || ptzPanelOverVideo) && ptzCapabilities[camera.id]?.supported ? (
                    <FloatingCameraPtz camera={camera} capability={ptzCapabilities[camera.id]}
                      tileFullscreen={tileFullscreen} controlsId={`live-ptz-${camera.id}`}
                      expanded={ptzPanelOverVideo} onToggle={() => togglePtz(camera.id)} onClose={closePtz}
                      position={ptzPositions[tile.id]}
                      onPositionChange={position => setPtzPositions(previous => ({ ...previous, [tile.id]: position }))}
                      speed={ptzPreferences[camera.id]?.speed} onSpeedChange={speed => ptzPreference(camera.id, { speed })}
                      pointActive={ptzPointCameraId === camera.id} onPointModeChange={active => pointMode(camera.id, active)}
                      areaZoomActive={ptzAreaCameraId === camera.id} onAreaZoomModeChange={active => areaMode(camera.id, active)} />
                  ) : null}
                </div>

                {!columnGrid && ["top-left", "top-right", "bottom-left", "bottom-right"].map((corner) => (
                  <button
                    key={corner}
                    type="button"
                    className={`workspaceResizeHandle liveWorkspaceResizeHandle ${corner}`}
                    title={TEXT.resize}
                    aria-label={TEXT.resize}
                    onPointerDown={(event) => startResize(event, tile, corner)}
                  />
                ))}
              </div>
              </Fragment>
            );
          })}
        </section>
      </div>
    </Layout>
  );
}
