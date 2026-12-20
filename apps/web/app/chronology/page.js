"use client";

import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { orderedChronologyCameras, sameChronologyCameraGroup } from "../../lib/chronologyCameraCatalog";
import { savedFrameRatio } from "../../lib/frameAspectRatio";
import { createSidebarCameraDrag, disposeSidebarCameraDrag, sidebarDropParts } from "../../lib/sidebarCameraDrag";
import { makeFrameRequest } from "../../lib/frameLayoutClient";
import { frameWorkspaceBounds, useWorkspaceColumnScroll, useWorkspaceFrameLayout } from "../../lib/useWorkspaceFrameLayout";
import { isWorkspaceGridMode, normalizeWorkspaceLayoutMode, readWorkspaceLayoutMode, saveWorkspaceLayoutMode, workspaceGridColumns } from "../../lib/workspaceEqualGrid";
import { createSerializedLayoutWriter } from "../../lib/serializedLayoutWriter";
import { useAuthSession } from "../../lib/useAuthSession";
import useCameraEventHandoff from "../../lib/useCameraEventHandoff";
import { cameraEventId, eventErrorKey } from "../../lib/cameraEvents";
import useChronologyClock from "../../lib/useChronologyClock";
import useChronologySources from "../../lib/useChronologySources";
import { archiveRangeCoverage, limitEmptyArchiveAdvance, mergeTimelineRangeResponses } from "../../lib/archiveRangeCoverage";
import useChronologyPlaybackCoordinator from "../../lib/useChronologyPlaybackCoordinator";
import { WORKSPACE_KEY, STORAGE_KEY, normalizeTile, readSavedTiles, migrationMarkerKey, saveTiles, dedupeTiles, nextZIndex, backendPayload, clamp, MIN_TILE_W, MIN_TILE_H, DEFAULT_W_PCT, DEFAULT_H_PCT } from "../../lib/chronologyWorkspaceLayout";
import Layout from "../../components/Layout";
import FramePriorityButton from "../../components/FramePriorityButton";
import WorkspaceGridChoice, { workspaceLayoutNotice } from "../../components/WorkspaceGridChoice";
import WorkspaceColumnButtons from "../../components/WorkspaceColumnButtons";
import ArchiveTilePlayer from "../../components/ArchiveTilePlayer";
import ChronologyTimeline from "../../components/ChronologyTimeline";
import EventWorkspaceFeed, { EventFeedTrigger } from "../../components/EventWorkspaceFeed";
import ArchiveExportDialog from "../../components/ArchiveExportDialog";
import ProductDateTimeField from "../../components/ProductDateTimePicker";
import useArchiveExport from "../../lib/useArchiveExport";
import { archiveClipOpen } from "../../lib/archiveExportActivity";
import { reconcilePlaybackMembership, timelineRangeFetchPlan, timelineRangeRetry, timelineRangeWindow, timelineRangeWindowCovers, timelineRangesNeedReload } from "../../lib/workspaceContinuity";
import { FULLSCREEN_TIMELINE_ZOOM_KEYS, TIMELINE_ZOOM_KEYS, TIMELINE_ZOOM_HOURS, archivePreviewWindow } from "../../lib/chronologyTimelineScale";
import { OperationToast, useModalBodyScrollLock } from "../../components/OperationFeedback";
import { apiFetch, getAuthToken } from "../../lib/api";
import {
  canExportRecordings,
  normalizeChronologyDownloadError,
  startChronologyCurrentRecordingDownload,
} from "../../lib/archiveExports";
import { chronologyClockFields, chronologyInputValue, chronologyInstant, chronologyPlayableBoundary,
  chronologyTimestampParam as formatProductTimestampParam } from "../../lib/chronologyTime";
import { useI18n } from "../../lib/i18n";
import {
  CHRONOLOGY_CAMERA_DROP_MIME,
  mergeSidebarCameraOrder,
  normalizeFramePriorityCameraId,
  resizeWorkspaceTile,
  sanitizeSidebarCameraOrder,
  visibleWorkspaceTiles,
} from "../../lib/workspaceLayoutCore";

const FRAME_ATTRIBUTES = ["data-natural-resolution", "data-playback-key", "data-frame-resolution-key"];

function recordedStream(camera) {
  return camera?.default_record_stream === "sub" ? "sub" : "main";
}
const DOUBLE_TAP_MS = 360;
const DOUBLE_TAP_DISTANCE_PX = 22;
const ZOOM_KEYS = TIMELINE_ZOOM_KEYS;
const ZOOM_HOURS = TIMELINE_ZOOM_HOURS;
const HYDRATION_INITIAL_TS = new Date(Date.UTC(2000, 0, 1, 0, 0, 0));

const SPEED_OPTIONS = [
  { value: 0.2, label: "0.2×" },
  { value: 0.5, label: "0.5×" },
  { value: 1, label: "1×" },
  { value: 2, label: "2×" },
  { value: 4, label: "4×" },
];

const CHRONOLOGY_TEXT = {
  previousRecording: "К предыдущей записи",
  nextRecording: "К следующей записи",
  noPreviousRecording: "Раньше записей нет",
  noNextRecording: "Дальше записей нет",
  recordingJumpError: "Не удалось найти запись",
  cameras: "\u041a\u0430\u043c\u0435\u0440\u044b",
  align: "\u0412\u044b\u0440\u043e\u0432\u043d\u044f\u0442\u044c",
  addAll: "\u0412\u0441\u0435",
  loadError: "\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0437\u0430\u0433\u0440\u0443\u0437\u0438\u0442\u044c \u043a\u0430\u043c\u0435\u0440\u044b",
  empty: "\u041f\u0435\u0440\u0435\u0442\u0430\u0449\u0438\u0442\u0435 \u043a\u0430\u043c\u0435\u0440\u0443 \u043d\u0430 workspace",
  camera: "\u041a\u0430\u043c\u0435\u0440\u0430",
  close: "\u0417\u0430\u043a\u0440\u044b\u0442\u044c",
  enterFullscreen: "\u0412\u043e \u0432\u0435\u0441\u044c \u044d\u043a\u0440\u0430\u043d",
  exitFullscreen: "\u0412\u044b\u0439\u0442\u0438 \u0438\u0437 fullscreen",
  fullscreenControls: "\u0423\u043f\u0440\u0430\u0432\u043b\u0435\u043d\u0438\u0435",
  hideFullscreenControls: "\u0421\u043a\u0440\u044b\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c",
  showFullscreenControls: "\u041f\u043e\u043a\u0430\u0437\u0430\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c",
  noArchiveAtTime: "\u041d\u0435\u0442 \u0437\u0430\u043f\u0438\u0441\u0438 \u043d\u0430 \u044d\u0442\u043e \u0432\u0440\u0435\u043c\u044f",
  archiveReady: "\u0410\u0440\u0445\u0438\u0432 \u043d\u0430\u0439\u0434\u0435\u043d",
  timeContext: "\u0412\u0440\u0435\u043c\u044f",
  rangeContext: "\u0414\u0438\u0430\u043f\u0430\u0437\u043e\u043d",
  play: "\u041f\u0443\u0441\u043a",
  pause: "\u041f\u0430\u0443\u0437\u0430",
  back10: "\u041d\u0430 10 \u0441\u0435\u043a\u0443\u043d\u0434 \u043d\u0430\u0437\u0430\u0434",
  forward10: "\u041d\u0430 10 \u0441\u0435\u043a\u0443\u043d\u0434 \u0432\u043f\u0435\u0440\u0435\u0434",
  collapseSidebar: "\u0421\u043a\u0440\u044b\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c \u043a\u0430\u043c\u0435\u0440",
  expandSidebar: "\u041e\u0442\u043a\u0440\u044b\u0442\u044c \u043f\u0430\u043d\u0435\u043b\u044c \u043a\u0430\u043c\u0435\u0440",
  collapseTimeline: "\u0421\u043a\u0440\u044b\u0442\u044c timeline",
  expandTimeline: "\u041f\u043e\u043a\u0430\u0437\u0430\u0442\u044c timeline",
  missing: "\u041a\u0430\u043c\u0435\u0440\u0430 \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u043d\u0430",
  resize: "\u0418\u0437\u043c\u0435\u043d\u0438\u0442\u044c \u0440\u0430\u0437\u043c\u0435\u0440",
  find: "\u041d\u0430\u0439\u0442\u0438",
  currentTime: "\u0412\u044b\u0431\u0440\u0430\u043d\u043e\u0435 \u0432\u0440\u0435\u043c\u044f",
  previewTime: "\u041f\u0440\u0435\u0434\u043f\u0440\u043e\u0441\u043c\u043e\u0442\u0440",
  duplicate: "\u041a\u0430\u043c\u0435\u0440\u0430 \u0443\u0436\u0435 \u0434\u043e\u0431\u0430\u0432\u043b\u0435\u043d\u0430",
  quickDownload: "\u0421\u043a\u0430\u0447\u0430\u0442\u044c \u0442\u0435\u043a\u0443\u0449\u0443\u044e \u0437\u0430\u043f\u0438\u0441\u044c",
  quickDownloadHelp: "\u0421\u043a\u0430\u0447\u0438\u0432\u0430\u0435\u0442 \u0438\u0441\u0445\u043e\u0434\u043d\u044b\u0439 \u0430\u0440\u0445\u0438\u0432\u043d\u044b\u0439 \u0444\u0430\u0439\u043b \u0434\u043b\u044f \u0432\u044b\u0431\u0440\u0430\u043d\u043d\u043e\u0439 \u043a\u0430\u043c\u0435\u0440\u044b \u0438 \u0442\u0435\u043a\u0443\u0449\u0435\u0433\u043e \u0432\u0440\u0435\u043c\u0435\u043d\u0438.",
  quickDownloadChooseHelp: "\u041e\u0442\u043a\u0440\u043e\u0435\u0442 \u0432\u044b\u0431\u043e\u0440 \u043a\u0430\u043c\u0435\u0440\u044b \u0434\u043b\u044f \u0441\u043a\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u044f \u0438\u0441\u0445\u043e\u0434\u043d\u043e\u0439 \u0437\u0430\u043f\u0438\u0441\u0438 \u0432 \u0442\u0435\u043a\u0443\u0449\u0435\u0435 \u0432\u0440\u0435\u043c\u044f.",
  quickDownloadReady: "\u0421\u043a\u0430\u0447\u0438\u0432\u0430\u043d\u0438\u0435 \u0442\u0435\u043a\u0443\u0449\u0435\u0439 \u0437\u0430\u043f\u0438\u0441\u0438 \u043d\u0430\u0447\u0430\u0442\u043e.",
  quickDownloadChoose: "\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043a\u0430\u043c\u0435\u0440\u0443",
  allCameras: "\u0412\u0441\u0435 \u043a\u0430\u043c\u0435\u0440\u044b",
  noRecordingShort: "\u043d\u0435\u0442 \u0437\u0430\u043f\u0438\u0441\u0438",
  downloadStartedShort: "\u0441\u0442\u0430\u0440\u0442",
  downloadFailedShort: "\u043e\u0448\u0438\u0431\u043a\u0430",
  exportEvidence: "\u0421\u043e\u0437\u0434\u0430\u0442\u044c \u043a\u043b\u0438\u043f",
  exportEvidenceHelpShort: "\u0421\u043e\u0437\u0434\u0430\u0435\u0442 \u0432\u0438\u0434\u0435\u043e\u043a\u043b\u0438\u043f \u0437\u0430 \u0432\u044b\u0431\u0440\u0430\u043d\u043d\u044b\u0439 \u043f\u0435\u0440\u0438\u043e\u0434 \u0438\u0437 \u0430\u0440\u0445\u0438\u0432\u0430.",
  exportTitle: "\u0421\u043e\u0437\u0434\u0430\u043d\u0438\u0435 \u043a\u043b\u0438\u043f\u0430",
  exportHelp: "\u041a\u043b\u0438\u043f \u0441\u043e\u0437\u0434\u0430\u0435\u0442\u0441\u044f \u0437\u0430 \u0432\u044b\u0431\u0440\u0430\u043d\u043d\u044b\u0439 \u043f\u0435\u0440\u0438\u043e\u0434 \u0438\u0437 \u0430\u0440\u0445\u0438\u0432\u0430. \u041f\u0430\u0441\u043f\u043e\u0440\u0442 \u043a\u043b\u0438\u043f\u0430 \u043f\u043e\u043c\u043e\u0433\u0430\u0435\u0442 \u043f\u0440\u043e\u0432\u0435\u0440\u0438\u0442\u044c \u043a\u0430\u043c\u0435\u0440\u0443, \u0432\u0440\u0435\u043c\u044f \u0438 \u0446\u0435\u043b\u043e\u0441\u0442\u043d\u043e\u0441\u0442\u044c \u0444\u0430\u0439\u043b\u0430.",
  exportLimits: "\u041b\u0438\u043c\u0438\u0442\u044b",
  exportCamera: "\u041a\u0430\u043c\u0435\u0440\u0430",
  exportPickCamera: "\u0412\u044b\u0431\u0435\u0440\u0438\u0442\u0435 \u043a\u0430\u043c\u0435\u0440\u0443",
  exportStart: "\u041d\u0430\u0447\u0430\u043b\u043e",
  exportEnd: "\u041a\u043e\u043d\u0435\u0446",
  exportReason: "\u041e\u0441\u043d\u043e\u0432\u0430\u043d\u0438\u0435",
  exportRun: "\u0421\u043e\u0437\u0434\u0430\u0442\u044c \u043a\u043b\u0438\u043f",
  exportManifest: "\u0421\u043a\u0430\u0447\u0430\u0442\u044c \u043f\u0430\u0441\u043f\u043e\u0440\u0442",
  exportManifestHelp: "\u041f\u0430\u0441\u043f\u043e\u0440\u0442 \u043a\u043b\u0438\u043f\u0430 \u2014 \u0442\u0435\u0445\u043d\u0438\u0447\u0435\u0441\u043a\u0438\u0439 \u0444\u0430\u0439\u043b \u0434\u043b\u044f \u043f\u0440\u043e\u0432\u0435\u0440\u043a\u0438, \u0441 \u043a\u0430\u043a\u043e\u0439 \u043a\u0430\u043c\u0435\u0440\u044b \u0438 \u0437\u0430 \u043a\u0430\u043a\u043e\u0439 \u043f\u0435\u0440\u0438\u043e\u0434 \u0441\u043e\u0437\u0434\u0430\u043d \u043a\u043b\u0438\u043f.",
  exportReady: "\u041a\u043b\u0438\u043f \u0433\u043e\u0442\u043e\u0432.",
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

function ChronologyScissorsIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <circle cx="5.5" cy="6.5" r="3" className="chronologyIconCutout"></circle>
      <circle cx="5.5" cy="17.5" r="3" className="chronologyIconCutout"></circle>
      <path d="M8.3 8.3 20.5 19.2"></path>
      <path d="M8.3 15.7 20.5 4.8"></path>
    </svg>
  );
}

function ChronologyDownloadIcon() {
  return (
    <svg viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <path d="M12 4.6v10.2"></path>
      <path d="m7.8 10.8 4.2 4.2 4.2-4.2"></path>
      <path d="M5.8 19.4h12.4"></path>
    </svg>
  );
}

function ChronologyRecordingJumpIcon({ previous }) {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill="currentColor">
      <path d="M6 5v14l10-7zM17 5h2v14h-2z" transform={previous ? "translate(24 0) scale(-1 1)" : undefined} />
    </svg>
  );
}


function pointerDistance(a, b) {
  if (!a || !b) return Number.POSITIVE_INFINITY;
  return Math.hypot(Number(a.x) - Number(b.x), Number(a.y) - Number(b.y));
}

function getNow() {
  return new Date();
}

function formatPlaybackClock(fields) {
  return fields ? `${fields.date.slice(8)}.${fields.date.slice(5, 7)}.${fields.date.slice(0, 4)} ${fields.time}` : "--";
}

function formatPlaybackDateTime(dt, timezone) {
  return formatPlaybackClock(chronologyClockFields(dt, timezone));
}

async function resolveCalendarTimestamp(value) {
  const instant = chronologyInstant(value);
  if (Number.isFinite(instant.getTime())) return instant;
  const resolved = await apiFetch(`/chronology/resolve-time?ts=${encodeURIComponent(value)}`);
  return chronologyInstant(resolved?.timestamp_utc);
}


export default function ChronologyPage() {
  const { text, t } = useI18n();
  const TEXT = useMemo(
    () => Object.fromEntries(Object.entries(CHRONOLOGY_TEXT).map(([key, value]) => [key, text(value)])),
    [text]
  );
  const initialTs = HYDRATION_INITIAL_TS;
  const initialForm = chronologyClockFields(initialTs);
  const workspaceRef = useRef(null);
  const timelinePanelRef = useRef(null);
  const hydratedRef = useRef(false);
  const backendReadyRef = useRef(false);
  const eventViewRef = useRef(false);
  const eventCameraRef = useRef(null);
  const saveTimerRef = useRef(null);
  const pendingLayoutSaveRef = useRef(null);
  const lastBackendLayoutPayloadRef = useRef("");
  // Keep the exact fold and milliseconds when the operator reuses form
  // values copied from the timeline. Only actual typing creates a local input.
  const formInstantRef = useRef(initialTs);
  const formEditRevisionRef = useRef(0);
  const [productTimezone, setProductTimezone] = useState("UTC");
  const [formClockReady, setFormClockReady] = useState(false);
  const tilesRef = useRef([]);
  const isScrubbingRef = useRef(false);
  const rangesRequestIdRef = useRef(0);
  const loadedRangesWindowRef = useRef(null);
  const rangesInFlightRef = useRef(null);
  const failedRangesRef = useRef(null);
  const rangeRetryTimerRef = useRef(null);
  const [rangeRetryRevision, setRangeRetryRevision] = useState(0);
  const seekActionIdRef = useRef(0);
  const activeSeekActionRef = useRef(null);
  const recordingJumpRef = useRef(null);
  const playWasActiveRef = useRef(false);
  const shellRef = useRef(null);
  const tileRefs = useRef(new Map());
  const tileVideoRefs = useRef(new Map());
  const fullscreenControlsTimerRef = useRef(null);
  const downloadChooserRef = useRef(null);
  const sidebarGestureRef = useRef({ pointer: null, lastTap: null, doubleTapSuppression: null });
  const lastTileTapRef = useRef(null);
  const tileFullscreenReturnStateRef = useRef(null);
  const fullscreenModeRef = useRef(null);

  const [cameras, setCameras] = useState([]);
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
  const [recordingJumpDirection, setRecordingJumpDirection] = useState(null);
  const cameraLoadErrorRef = useRef("");
  const [dragState, setDragState] = useState(null);
  const [resizeState, setResizeState] = useState(null);
  const [draggedSidebarCameraId, setDraggedSidebarCameraId] = useState("");
  const [sidebarDropTargetCameraId, setSidebarDropTargetCameraId] = useState("");
  const [sidebarPointerDragMode, setSidebarPointerDragMode] = useState("");
  const [sidebarDragPreview, setSidebarDragPreview] = useState(null);
  const emptyPlaybackClockRef = useRef(false);
  const rangeCoverageRef = useRef(null);
  const limitEmptyAdvanceRef = useRef(null);
  const playbackBridgeRef = useRef(null);
  const eventPlaybackRef = useRef(null);
  const [eventPreparing, setEventPreparing] = useState(false);
  const { currentTs, setCurrentTs, currentTsRef, previewTs, setPreviewTs,
    speed, setSpeed, isPlaying, setIsPlaying } = useChronologyClock(initialTs, isScrubbingRef, {
      mediaDriven: true, emptyPlaybackRef: emptyPlaybackClockRef, limitEmptyAdvanceRef,
    });
  const { playbackCoordinator, startPlaybackCoordinator, cancelPlaybackCoordinator,
    releasePlaybackCoordinator, handleTilePlaybackState, registerPlaybackTile, setPlaybackMembership } = useChronologyPlaybackCoordinator(setIsPlaying, {
      getTargetMs: () => currentTsRef.current?.getTime(),
      onEmptyMode: empty => { emptyPlaybackClockRef.current = empty; },
      onProgress: ms => {
        if (!Number.isFinite(ms)) return;
        if (eventPlaybackRef.current && eventPlaybackRef.current.targetMs !== ms) eventPlaybackRef.current = null;
        setCurrentTs(new Date(ms));
      },
      onHold: (ms, reason) => {
        if (!Number.isFinite(ms)) return;
        setCurrentTs(new Date(ms));
        // Reactive holds can cross a file boundary too (membership/drift), not
        // just ended. The source resolver reuses every still-covering interval.
        if (reason !== "seek") playbackBridgeRef.current?.(ms);
      },
    });
  const playPending = Boolean(eventPreparing || (playbackCoordinator?.releaseState === "holding" && playbackCoordinator.shouldResume));
  const playRequested = Boolean(isPlaying || playPending);
  const playButtonState = playPending ? "isWaiting" : isPlaying ? "isPlaying" : "";
  const [date, setDate] = useState(initialForm.date);
  const [invalidDate, setInvalidDate] = useState(false);
  const [time, setTime] = useState(initialForm.time);
  const [zoomKey, setZoomKey] = useState("24h");
  const [fullscreenZoomKey, setFullscreenZoomKey] = useState("15m");
  const [rangesData, setRangesData] = useState({});
  const [rangesLoading, setRangesLoading] = useState(false);
  const [rangesError, setRangesError] = useState(false);
  const [isTimelinePreviewing, setIsTimelinePreviewing] = useState(false);
  const [fullscreenTileId, setFullscreenTileId] = useState(null);
  const rememberColumnScroll = useWorkspaceColumnScroll(workspaceRef, columnGrid, fullscreenTileId);
  const rangesZoomKey = fullscreenTileId ? fullscreenZoomKey : zoomKey;
  const [fullscreenControlsVisible, setFullscreenControlsVisible] = useState(true);
  const [isSystemFullscreen, setIsSystemFullscreen] = useState(false);
  const [eventFeedView, setEventFeedView] = useState("closed");
  const [eventSeek, setEventSeek] = useState(null);
  const [isSidebarCollapsed, setIsSidebarCollapsed] = useState(true);
  const [isTimelineCollapsed, setIsTimelineCollapsed] = useState(false);
  const [currentUser, setCurrentUser] = useState(null);
  const canUseEventFeed = currentUser?.permissions?.includes("view_live") === true;
  const [exportModal, setExportModal] = useState(null);
  const exportController = useArchiveExport();
  const exportDraftRef = useRef(null);
  const exportBusy = exportController.busy;
  useModalBodyScrollLock(Boolean(exportModal));
  const [exportSelection, setExportSelection] = useState(null);
  const [exportPreviewData, setExportPreviewData] = useState(null);
  const [quickDownloadBusy, setQuickDownloadBusy] = useState(false);
  const [downloadChooserOpen, setDownloadChooserOpen] = useState(false);
  const [downloadResults, setDownloadResults] = useState([]);

  function showWorkspaceError(message) {
    setOperationToast({ id: `chronology-action-error-${Date.now()}`, title: message || TEXT.loadError, tone: "error" });
  }

  function isWorkspaceCurrent(ownerSession, generation) {
    return generation === workspaceGenerationRef.current && getAuthToken() === ownerSession;
  }

  function getEventPlaybackAt(targetMs) {
    const event = eventPlaybackRef.current;
    return event && event.targetMs === targetMs && isWorkspaceCurrent(event.ownerSession, event.generation)
      && tilesRef.current.some(tile => tile.id === event.tileId && String(tile.cameraId) === event.cameraId) ? event : null;
  }

  function captureWorkspaceLookup() {
    const session = workspaceSession, generation = workspaceGenerationRef.current;
    return () => isWorkspaceCurrent(session, generation);
  }

  async function loadCameras(ownerSession = workspaceSession, generation = workspaceGenerationRef.current) {
    if (!isWorkspaceCurrent(ownerSession, generation)) return;
    try {
      const data = await apiFetch("/chronology/cameras");
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      cameraLoadErrorRef.current = "";
      const loaded = Array.isArray(data) ? data : [];
      const retained = eventCameraRef.current;
      setCameras(retained && !loaded.some(camera => String(camera.id) === String(retained.id)) ? [...loaded, retained] : loaded);
    } catch (err) {
      if (!isWorkspaceCurrent(ownerSession, generation)) return;
      if (cameraLoadErrorRef.current !== (err.message || TEXT.loadError)) {
        cameraLoadErrorRef.current = err.message || TEXT.loadError;
        showWorkspaceError(cameraLoadErrorRef.current);
      }
    } finally {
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
      setCurrentUser(user);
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
    let cancelled = false;
    function initialize(timezone) {
      if (cancelled) return;
      setProductTimezone(timezone || "UTC");
      setFormClockReady(true);
      if (currentTsRef.current === initialTs) {
        const now = getNow();
        currentTsRef.current = now;
        setCurrentTs(now);
        setPreviewTs(now);
        if (formInstantRef.current === initialTs) formInstantRef.current = now;
      }
      if (!formInstantRef.current) return;
      const next = chronologyClockFields(formInstantRef.current, timezone);
      setDate(next.date);
      setTime(next.time);
    }
    apiFetch("/system/status").then(status => initialize(status?.timezone)).catch(() => initialize("UTC"));
    return () => { cancelled = true; };
  }, []);

  useEffect(() => {
    const ownerSession = workspaceSession;
    const generation = ++workspaceGenerationRef.current;
    invalidateSeekActions();
    setRecordingJumpDirection(null);
    playbackResolverRef.current.invalidate();
    eventViewRef.current = Boolean(cameraEventId(window.location.search));
    eventCameraRef.current = null;
    eventPlaybackRef.current = null;
    hydratedRef.current = backendReadyRef.current = false;
    cacheOwnerRef.current = null;
    lastBackendLayoutPayloadRef.current = "";
    setTiles([]); setSidebarCameraOrder([]); setLastPersistedSidebarCameraOrder([]);
    setLayoutMode("manual");
    setFramePriorityCameraId(null);
    setWorkspaceLayoutReady(false);
    setCameras([]); setCamerasLoaded(false); setCurrentUser(null);
    setExportModal(null); setIsPlaying(false); setFullscreenTileId(null);
    cancelPlaybackCoordinator("session-changed");
    exportDraftRef.current = null;
    setQuickDownloadBusy(false); setDownloadChooserOpen(false); setDownloadResults([]);
    const writer = createSerializedLayoutWriter((payload) => apiFetch(`/users/me/workspaces/${WORKSPACE_KEY}/layout`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    }), { scope: WORKSPACE_KEY, ownerSession });
    layoutWriterRef.current = writer;
    if (ownerSession) {
      loadWorkspaceLayout(ownerSession, generation);
      loadCameras(ownerSession, generation);
    }
    return () => {
      recordingJumpRef.current?.abort();
      recordingJumpRef.current = null;
      if (saveTimerRef.current) clearTimeout(saveTimerRef.current);
      pendingLayoutSaveRef.current?.();
      pendingLayoutSaveRef.current = null;
      workspaceGenerationRef.current += 1;
      hydratedRef.current = backendReadyRef.current = false;
      writer.dispose();
      rangesInFlightRef.current?.controller.abort();
      rangesInFlightRef.current = null;
      loadedRangesWindowRef.current = null;
      failedRangesRef.current = null;
      rangeCoverageRef.current = null;
      clearTimeout(rangeRetryTimerRef.current);
      rangesRequestIdRef.current += 1;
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

  const tileSourceKey = visibleTiles.map((tile) => `${tile.id}:${tile.cameraId}`).sort().join("|");
  useEffect(() => {
    tilesRef.current = visibleTiles;
    const event = eventPlaybackRef.current;
    if (event && !getEventPlaybackAt(event.targetMs)) eventPlaybackRef.current = null;
  }, [visibleTiles]);
  const { playbackMap, playbackMapRef, playbackResolverRef, resolvePlaybackForTimestamp } = useChronologySources({
    tilesRef, tileSourceKey, currentTs, currentTsRef, isPlaying, isScrubbingRef,
    formatProductTimestampParam, rangeCoverageRef, getEventPlaybackAt, captureWorkspaceLookup,
  });
  playbackBridgeRef.current = ms => resolvePlaybackForTimestamp(formatProductTimestampParam(new Date(ms)), false, false, ms);
  useEffect(() => { setPlaybackMembership(visibleTiles.map(tile => tile.id)); }, [tileSourceKey, setPlaybackMembership]);

  const frameLayoutKey = JSON.stringify([framePriorityCameraId, visibleTiles.map(tile => {
    const camera = cameraMap.get(String(tile.cameraId)), stream = recordedStream(camera);
    return [tile.id, tile.cameraId, stream, savedFrameRatio(camera, stream), playbackMap[tile.id]?.playbackKey];
  })]);
  const workspaceLayout = useWorkspaceFrameLayout({
    ready: workspaceLayoutReady && camerasLoaded, session: workspaceSession,
    mode: layoutMode, setMode: setLayoutMode, tiles, workspaceRef, readRequest: readFrameRequest, inputKey: frameLayoutKey,
    attributes: FRAME_ATTRIBUTES, setTiles, visibleTiles, selectVisible: activeLayoutTiles,
    tileBarSelector: ".chronologyTile:not(.fullscreen) .chronologyTileBar",
    notify: reason => setOperationToast(workspaceLayoutNotice(t, reason)),
  });

  const orderedCameras = useMemo(
    () => orderedChronologyCameras(cameras, sidebarCameraOrder, mergeSidebarCameraOrder),
    [cameras, sidebarCameraOrder]
  );

  function activeLayoutTiles(source) {
    return camerasLoaded ? visibleWorkspaceTiles(source, cameras) : dedupeTiles(source);
  }

  const selectedCameraIds = useMemo(() => (
    visibleTiles
      .map((tile) => String(tile.cameraId || ""))
      .filter(Boolean)
      .filter((value, index, arr) => arr.indexOf(value) === index)
  ), [visibleTiles]);
  limitEmptyAdvanceRef.current = (from, to) => limitEmptyArchiveAdvance(rangeCoverageRef.current, selectedCameraIds, from, to);

  const selectedCameraNames = useMemo(() => {
    const result = {};
    selectedCameraIds.forEach((id) => {
      const camera = cameraMap.get(String(id));
      result[String(id)] = camera?.name || `${TEXT.camera} ${id}`;
    });
    return result;
  }, [selectedCameraIds, cameraMap]);
  const exportCameraOptions = useMemo(() => selectedCameraIds
    .map(id => cameraMap.get(id))
    .filter(Boolean), [selectedCameraIds, cameraMap]);

  const quickDownloadCameraIds = useMemo(() => {
    const result = [];
    visibleTiles.forEach((tile) => {
      const cameraId = String(tile.cameraId || "");
      const playback = playbackMap[tile.id];
      if (!cameraId || !playback?.hasVideo || result.includes(cameraId)) return;
      result.push(cameraId);
    });
    return result;
  }, [visibleTiles, playbackMap]);

  const quickDownloadCameraNames = useMemo(() => {
    const result = {};
    quickDownloadCameraIds.forEach((id) => {
      const camera = cameraMap.get(String(id));
      result[String(id)] = camera?.name || `${TEXT.camera} ${id}`;
    });
    return result;
  }, [quickDownloadCameraIds, cameraMap]);

  const selectedCameraKey = selectedCameraIds.slice().sort().join(",");
  const quickDownloadCameraKey = quickDownloadCameraIds.join(",");
  const timelineTs = previewTs || currentTs;
  const timelineSecond = Math.floor(timelineTs.getTime() / 1000);
  const committedSecond = Math.floor(currentTs.getTime() / 1000);
  const timelineClock = useMemo(() => chronologyClockFields(new Date(timelineSecond * 1000), productTimezone),
    [timelineSecond, productTimezone]);
  const timelineLabel = formatPlaybackClock(timelineClock);
  const committedLabel = useMemo(() => formatPlaybackDateTime(new Date(committedSecond * 1000), productTimezone),
    [committedSecond, productTimezone]);
  const canExport = canExportRecordings(currentUser);
  const readyClipHandler = useRef(null);
  readyClipHandler.current = event => {
    if (!canExport || exportModal || event.defaultPrevented || document.querySelector(".archiveClipDialog")) return;
    event.preventDefault();
    openExportModal(event.detail);
  };
  useEffect(() => {
    const show = event => readyClipHandler.current?.(event);
    window.addEventListener(archiveClipOpen, show);
    return () => window.removeEventListener(archiveClipOpen, show);
  }, []);

  const exportPreview = useMemo(() => archivePreviewWindow(exportSelection), [exportSelection]);
  const exportLaneKey = selectedCameraIds.join(",");
  const exportWindowKey = exportPreview && exportLaneKey ? `${exportLaneKey}:${exportPreview.fromMs}:${exportPreview.toMs}` : "";
  useEffect(() => {
    if (!exportWindowKey) return;
    const request = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const params = new URLSearchParams({ camera_ids: exportLaneKey,
          from: new Date(exportPreview.fromMs).toISOString(), to: new Date(exportPreview.toMs).toISOString() });
        const data = await apiFetch(`/chronology/ranges?${params}`, { signal: request.signal });
        if (!request.signal.aborted) setExportPreviewData({ key: exportWindowKey, data: data?.items || {} });
      } catch (_) { if (!request.signal.aborted) setExportPreviewData({ key: exportWindowKey, error: true }); }
    }, 420);
    return () => { clearTimeout(timer); request.abort(); };
  }, [exportWindowKey]);

  useEffect(() => {
    if (!downloadChooserOpen) return undefined;
    function handlePointerDown(event) {
      if (!downloadChooserRef.current?.contains(event.target)) {
        setDownloadChooserOpen(false);
      }
    }
    function handleKeyDown(event) {
      if (event.key === "Escape") {
        setDownloadChooserOpen(false);
      }
    }
    document.addEventListener("mousedown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("mousedown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [downloadChooserOpen]);

  useEffect(() => {
    setDownloadChooserOpen(false);
  }, [selectedCameraKey, quickDownloadCameraKey, tileSourceKey, date, time]);

  useEffect(() => {
    setDownloadChooserOpen(false);
  }, [timelineTs?.getTime?.()]);

  function workspaceBounds() {
    return workspaceRef.current?.getBoundingClientRect() || null;
  }

  function normalizeTargetTs() {
    const normalizedDate = date || chronologyClockFields(getNow(), productTimezone).date;
    const normalizedTime = time && time.trim() ? time.trim() : "00:00:00";
    const finalTime = normalizedTime.length === 5 ? `${normalizedTime}:00` : normalizedTime;
    return `${normalizedDate}T${finalTime}`;
  }

  function syncFormDateTime(nextDate) {
    const next = chronologyClockFields(nextDate, productTimezone);
    formInstantRef.current = nextDate;
    setDate(next.date);
    setInvalidDate(false);
    setTime(next.time);
  }

  function editFindMoment(value) {
    formInstantRef.current = null;
    formEditRevisionRef.current += 1;
    const [day, clock] = value.split("T");
    setDate(day);
    setTime(clock);
  }

  function commitCurrentTimestamp(nextDate) {
    setCurrentTs(nextDate);
    setPreviewTs(nextDate);
    syncFormDateTime(nextDate);
  }

  useCameraEventHandoff({ ready: workspaceLayoutReady && camerasLoaded, mode: "archive",
    onError: error => showWorkspaceError(t(`cameraEvents.errors.${eventErrorKey(error)}`)),
    onTarget: (target, stillCurrent) => {
      const instant = chronologyPlayableBoundary(target.timestamp_utc);
      const cameraId = String(target.camera_id || "");
      if (!Number.isFinite(instant.getTime()) || !cameraId) { showWorkspaceError(t("cameraEvents.errors.event_archive_unavailable")); return; }
      const camera = cameraMap.get(cameraId) || { id: target.camera_id, name: target.camera_name };
      eventCameraRef.current = camera;
      setCameras(previous => previous.some(value => String(value.id) === String(camera.id)) ? previous : [...previous, camera]);
      const tile = { id: `event-${target.camera_id}-${Date.now()}`, cameraId: String(target.camera_id), xPct: .06, yPct: .06, wPct: .85, hPct: .85, z: nextZIndex(tiles) };
      const seek = () => {
        invalidateSeekActions(); cancelPlaybackCoordinator("event-navigation"); setIsPlaying(false);
        setEventSeek({ date: instant, cameraId, playbackRef: target.playback_ref, stillCurrent });
      };
      if (eventViewRef.current) { workspaceLayout.cancel(); setTiles([tile]); seek(); }
      else if (tiles.some(value => String(value.cameraId) === cameraId)) seek();
      else workspaceLayout.add([tile], { valid: stillCurrent, done: seek });
    },
  });

  function openWorkspaceEvent(target, stillCurrent) {
    if (!stillCurrent()) return false;
    const date = chronologyPlayableBoundary(target.timestamp_utc);
    const cameraId = String(target.camera_id || "");
    if (!Number.isFinite(date.getTime()) || !cameraId || !workspaceLayoutReady || !camerasLoaded) {
      throw { code: "event_archive_unavailable" };
    }
    if (!cameraMap.has(cameraId)) {
      setCameras(previous => previous.some(camera => String(camera.id) === cameraId) ? previous
        : [...previous, { id: target.camera_id, name: target.camera_name, deleted: true }]);
    }
    const seek = { date, cameraId, playbackRef: target.playback_ref, stillCurrent };
    if (tiles.some(tile => String(tile.cameraId) === cameraId)) {
      setEventSeek(seek);
      return true;
    }
    const bounds = workspaceBounds();
    const extra = Math.min(tiles.length * 28 / Math.max(bounds?.width || 1, 1), .18);
    const wPct = clamp(DEFAULT_W_PCT, MIN_TILE_W / Math.max(bounds?.width || 1024, 1), .95);
    const hPct = clamp(DEFAULT_H_PCT, MIN_TILE_H / Math.max(bounds?.height || 640, 1), .95);
    const tile = { id: "workspace-event-" + cameraId, cameraId, wPct, hPct,
      xPct: clamp(.5 - wPct / 2 + extra, 0, 1 - wPct),
      yPct: clamp(.39 + extra / 2, 0, 1 - hPct), z: nextZIndex(tiles) };
    return new Promise(resolve => {
      const accepted = workspaceLayout.add([tile], { valid: stillCurrent, cancelled: () => resolve(false), done: () => {
        setEventSeek(seek);
        resolve(true);
      } });
      if (!accepted) resolve(false);
    });
  }

  useEffect(() => {
    if (!canUseEventFeed) setEventFeedView("closed");
  }, [canUseEventFeed]);

  function toggleEventFeed() {
    setEventFeedView(view => view === "expanded" ? "collapsed" : "expanded");
  }

  useEffect(() => {
    if (!eventSeek) return;
    if (!eventSeek.stillCurrent()) { setEventSeek(null); return; }
    const tile = visibleTiles.find(tile => String(tile.cameraId) === eventSeek.cameraId);
    if (!tile) return;
    setEventSeek(null);
    if (fullscreenTileId && fullscreenTileId !== tile.id) {
      setFullscreenTileId(tile.id);
      setFullscreenControlsVisible(true);
    }
    handleTimelineSelect(eventSeek.date, true, eventSeek);
  }, [eventSeek, visibleTiles]);

  function cancelRecordingJump() {
    const request = recordingJumpRef.current;
    if (!request) return;
    recordingJumpRef.current = null;
    request.abort();
    setRecordingJumpDirection(null);
  }

  function startSeekAction(playIntent) {
    cancelRecordingJump();
    eventPlaybackRef.current = null;
    setEventPreparing(false);
    playbackResolverRef.current.invalidate();
    seekActionIdRef.current += 1;
    const action = {
      id: seekActionIdRef.current,
      shouldResume: playIntent ?? playRequested,
    };
    activeSeekActionRef.current = action;
    cancelPlaybackCoordinator("seeking");
    return action;
  }

  function invalidateSeekActions() {
    cancelRecordingJump();
    seekActionIdRef.current += 1;
    activeSeekActionRef.current = null;
    setEventPreparing(false);
  }


  function addTile(cameraId, clientX, clientY) {
    if (!hydratedRef.current) return;
    const bounds = workspaceBounds();
    if (!bounds) return;
    const normalizedCameraId = String(cameraId || "");

    const minWPct = MIN_TILE_W / Math.max(bounds.width, 1);
    const minHPct = MIN_TILE_H / Math.max(bounds.height, 1);
    const wPct = clamp(DEFAULT_W_PCT, minWPct, 0.95);
    const hPct = clamp(DEFAULT_H_PCT, minHPct, 0.95);
    const xPct = clamp((clientX - bounds.left) / bounds.width - wPct / 2, 0, 1 - wPct);
    const yPct = clamp((clientY - bounds.top) / bounds.height - 0.03, 0, 1 - hPct);

    if (tiles.some(tile => String(tile.cameraId) === normalizedCameraId)) {
      setOperationToast({ id: `chronology-duplicate-${Date.now()}`, title: TEXT.duplicate, tone: "info" });
      return;
    }
    workspaceLayout.add([{ id: `${cameraId}-${Date.now()}`, cameraId: normalizedCameraId,
      xPct, yPct, wPct, hPct, z: nextZIndex(tiles) }]);
  }

  function addTileFromSidebar(cameraId) {
    const bounds = workspaceBounds();
    if (!bounds) return;
    const activeCount = activeLayoutTiles(tiles).length;
    const offset = Math.min(activeCount * 28, Math.max(bounds.width * 0.18, 1));
    addTile(cameraId, bounds.left + bounds.width / 2 + offset, bounds.top + bounds.height * 0.42 + offset / 2);
  }

  function updateTile(tileId, patch) {
    setTiles((prev) =>
      dedupeTiles(prev.map((tile) => (tile.id === tileId ? normalizeTile({ ...tile, ...patch }) : tile)))
    );
  }

  function removeTile(tileId) {
    workspaceLayout.cancel();
    if (eventPlaybackRef.current?.tileId === tileId) {
      eventPlaybackRef.current = null;
      if (eventPreparing) {
        invalidateSeekActions();
        playbackResolverRef.current.invalidate();
      }
    }
    // Membership owns the barrier. Removing one tile must not cancel the
    // remaining group's play intent (including a group waiting on this tile).
    if (!tilesRef.current.some((tile) => tile.id !== tileId)) {
      invalidateSeekActions();
      playbackResolverRef.current.invalidate();
      setIsPlaying(false);
    }
    setTiles((prev) => prev.filter((tile) => tile.id !== tileId));
    setFullscreenTileId((prev) => (prev === tileId ? null : prev));
    // useChronologySources owns membership cleanup; there is no page-local setter.
  }

  function removeAllTiles() {
    workspaceLayout.cancel();
    invalidateSeekActions();
    cancelPlaybackCoordinator("all-tiles-removed");
    playbackResolverRef.current.invalidate();
    tilesRef.current = [];
    setIsPlaying(false);
    setFullscreenTileId(null);
    setDragState(null);
    setResizeState(null);
    setDownloadChooserOpen(false);
    setTiles([]);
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
    const headerHeight = element.querySelector(".chronologyTile:not(.fullscreen) .chronologyTileBar")?.getBoundingClientRect().height || 34;
    const views = nextTiles.map(tile => ({ ...tile, stream: recordedStream(cameraMap.get(String(tile.cameraId))) }));
    const measuredFrames = new Map();
    for (const tile of views) {
      const player = tileRefs.current.get(tile.id)?.querySelector("[data-natural-resolution]");
      const currentKey = playbackMapRef.current[tile.id]?.playbackKey;
      if (!currentKey || player?.getAttribute("data-playback-key") !== currentKey
        || player.getAttribute("data-frame-resolution-key") !== currentKey) continue;
      const [width, height] = (player.getAttribute("data-natural-resolution") || "").split("x").map(Number);
      measuredFrames.set(tile.id, { cameraId: String(tile.cameraId), stream: tile.stream, width, height });
    }
    return makeFrameRequest(views, cameraMap, bounds, { headerHeight, measuredFrames, framePriorityCameraId,
      minimumWidth: 0.05 * bounds.width, minimumHeight: 0.05 * bounds.height });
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
    workspaceLayout.add(orderedCameras.filter(camera => !camera.deleted).map((camera, idx) => normalizeTile({
      id: `${camera.id}-${Date.now()}-${idx}`, cameraId: String(camera.id),
      xPct: 0, yPct: 0, wPct: DEFAULT_W_PCT, hPct: DEFAULT_H_PCT, z: z + idx,
    })), { all: true });
  }

  function handleDrop(event) {
    event.preventDefault();
    const cameraId = event.dataTransfer.getData(CHRONOLOGY_CAMERA_DROP_MIME);
    if (cameraId) addTile(cameraId, event.clientX, event.clientY);
    setDraggedSidebarCameraId("");
    setSidebarDropTargetCameraId("");
  }

  const { sidebarCameraHandlers, sidebarCameraHandleKeyDown } = createSidebarCameraDrag({
    gestureRef: sidebarGestureRef,
    isReady: () => hydratedRef.current,
    orderedCameras,
    canReorder: (sourceId, targetId) => sameChronologyCameraGroup(cameras, sourceId, targetId),
    workspaceBounds,
    cameraLabel: TEXT.camera,
    setSidebarCameraOrder,
    setDraggedSidebarCameraId,
    setSidebarDropTargetCameraId,
    setSidebarPointerDragMode,
    setSidebarDragPreview,
    addToWorkspace: (cameraId, _stream, x, y) => addTile(cameraId, x, y),
    addFromSidebar: addTileFromSidebar,
  });
  useEffect(() => {
    const gesture = sidebarGestureRef.current;
    setDraggedSidebarCameraId(""); setSidebarDropTargetCameraId("");
    setSidebarPointerDragMode(""); setSidebarDragPreview(null);
    return () => disposeSidebarCameraDrag(gesture);
  }, [workspaceSession]);

  function startMove(event, tile) {
    if (fullscreenTileId || columnGrid) return;
    if (event.button !== 0) return;
    if (event.target?.closest?.("[data-chronology-tile-video-id], button, select, input, textarea, a")) return;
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

  async function enterTileFullscreen(tileId) {
    rememberColumnScroll();
    const root = shellRef.current;
    if (!root) return;
    const returnState = { isSystemFullscreen, isSidebarCollapsed };
    tileFullscreenReturnStateRef.current = returnState;
    fullscreenModeRef.current = "tile";
    setIsSystemFullscreen(false);
    setFullscreenTileId(tileId);
    setFullscreenControlsVisible(true);
    if (document.fullscreenElement === root) return;

    try {
      await root.requestFullscreen?.();
    } catch (_) {
      // Keep the established CSS fullscreen fallback if native fullscreen is unavailable.
    }
  }

  async function exitTileFullscreen() {
    const returnState = tileFullscreenReturnStateRef.current;
    tileFullscreenReturnStateRef.current = null;
    fullscreenModeRef.current = returnState?.isSystemFullscreen ? "workspace" : null;
    setFullscreenTileId(null);
    setFullscreenControlsVisible(true);
    if (returnState?.isSystemFullscreen) {
      setIsSystemFullscreen(true);
      setIsSidebarCollapsed(returnState.isSidebarCollapsed);
      return;
    }
    if (document.fullscreenElement === shellRef.current) {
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

  function handleTileVideoTouchDoubleTap(tileId, zone) {
    if (zone === "left") {
      seekBySeconds(-10);
      return;
    }
    if (zone === "right") {
      seekBySeconds(10);
      return;
    }
    toggleTileFullscreen(tileId);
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
    if (event.target?.closest?.("button, select, input, textarea, a")) return;
    if (dragState || resizeState) return;
    if (event.pointerType === "mouse" || event.pointerType === "touch") return;
    event.stopPropagation();
    handleTileSurfaceTap(tileId, { x: event.clientX, y: event.clientY });
  }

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


  async function handleFind(requested) {
    const typed = typeof requested === "string" && requested !== normalizeTargetTs() ? requested : null;
    if (invalidDate && !typed) return;
    const action = startSeekAction(false);
    const revision = formEditRevisionRef.current;
    const ownerSession = workspaceSession;
    const generation = workspaceGenerationRef.current;
    const isCurrent = () => seekActionIdRef.current === action.id && formEditRevisionRef.current === revision
      && isWorkspaceCurrent(ownerSession, generation);
    setIsPlaying(false);
    setIsTimelinePreviewing(false);
    let targetDate;
    try {
      targetDate = (!typed && formInstantRef.current) || await resolveCalendarTimestamp(typed || normalizeTargetTs());
      if (!Number.isFinite(targetDate.getTime())) throw new Error("Invalid timestamp");
    } catch (_) {
      if (isCurrent()) showWorkspaceError(TEXT.loadError);
      return;
    }
    if (!isCurrent()) return;
    const targetTs = formatProductTimestampParam(targetDate);
    commitCurrentTimestamp(targetDate);
    const result = await resolvePlaybackForTimestamp(targetTs, false, false, targetDate.getTime());
    if (!result.applied || !isCurrent()) {
      return;
    }
    const expectedTileIds = tilesRef.current.map((tile) => tile.id);
    const coordinator = startPlaybackCoordinator({ targetTs, shouldResume: false, expectedTileIds });
    if (!expectedTileIds.length) {
      releasePlaybackCoordinator(coordinator.id, "released");
    }
  }

  function acknowledgePlay(event) {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    event?.currentTarget?.querySelector(".chronologyPlayGlyph")?.animate?.(
      [{ transform: "scale(1)", opacity: 1 }, { transform: "scale(0.72)", opacity: 0.55 }, { transform: "scale(1)", opacity: 1 }],
      { duration: 260, easing: "ease-out" }
    );
  }

  function handlePlay() {
    const targetDate = currentTsRef.current || getNow();
    const event = getEventPlaybackAt(targetDate.getTime());
    if (event) {
      // Do not release the coordinator against a cached overlapping file.
      return handleTimelineSelect(targetDate, true, event);
    }
    invalidateSeekActions();
    if (!currentTsRef.current) {
      commitCurrentTimestamp(targetDate);
    }
    const expectedTileIds = tilesRef.current.map((tile) => tile.id);
    startPlaybackCoordinator({
      targetTs: formatProductTimestampParam(targetDate),
      shouldResume: true,
      expectedTileIds,
    });
    setIsPlaying(false);
    void resolvePlaybackForTimestamp(formatProductTimestampParam(targetDate), false, false, targetDate.getTime());
  }

  function handlePause() {
    setEventSeek(null);
    invalidateSeekActions();
    playbackResolverRef.current.invalidate();
    cancelPlaybackCoordinator("paused");
    setIsPlaying(false);
  }

  function formatDateTimeLocalInput(value) {
    return chronologyInputValue(value, productTimezone);
  }

  function openExportModal(readyJob) {
    const initialJob = typeof readyJob === "string" ? readyJob : "";
    if (!canExport || (exportBusy && !initialJob)) return;
    const center = timelineTs || currentTs || getNow();
    const contextKey = JSON.stringify([selectedCameraIds.slice().sort(), formatProductTimestampParam(center)]);
    if (exportDraftRef.current?.contextKey === contextKey) { setExportModal({ ...exportDraftRef.current, initialJob }); return; }
    const start = new Date(center.getTime() - 15_000);
    const end = new Date(center.getTime() + 15_000);
    setExportModal({
      contextKey,
      initialJob,
      cameraId: selectedCameraIds.length === 1 ? selectedCameraIds[0] : "",
      title: `${TEXT.exportEvidence} ${formatPlaybackDateTime(center, productTimezone)}`,
      reason: "",
      startTs: formatProductTimestampParam(start),
      endTs: formatProductTimestampParam(end),
    });
  }

  function closeExportModal() {
    exportDraftRef.current = exportModal;
    setExportSelection(null);
    setExportModal(null);
  }

  async function handleQuickDownload() {
    if (!quickDownloadCameraIds.length || quickDownloadBusy) return;
    if (quickDownloadCameraIds.length > 1) {
      setDownloadChooserOpen((prev) => !prev);
      return;
    }
    const [onlyCameraId] = quickDownloadCameraIds;
    await startQuickDownloadForCamera(onlyCameraId);
  }

  function quickDownloadTimestamp() {
    return formatProductTimestampParam(timelineTs || currentTs || getNow());
  }

  async function startQuickDownloadForCamera(cameraId, { notify = true, batch = null } = {}) {
    const ownerSession = workspaceSession;
    const generation = workspaceGenerationRef.current;
    const operation = { isCurrent: () => isWorkspaceCurrent(ownerSession, generation) };
    setDownloadChooserOpen(false);
    try {
      if (!batch) setQuickDownloadBusy(true);
      const timestamp = batch ? batch.timestamp : quickDownloadTimestamp();
      const playback = batch ? batch.playback : visibleTiles.map((tile) => playbackMapRef.current[tile.id])
        .find((item) => item?.hasVideo && String(item.cameraId) === String(cameraId));
      await startChronologyCurrentRecordingDownload(cameraId, timestamp, playback, operation);
      if (!operation.isCurrent()) return;
      const name = quickDownloadCameraNames[cameraId] || selectedCameraNames[cameraId] || `${TEXT.camera} ${cameraId}`;
      setDownloadResults((prev) => [...prev, { cameraId, name, status: TEXT.downloadStartedShort }].slice(-12));
      if (notify) {
        setOperationToast({
          id: `chronology-download-${cameraId}-${Date.now()}`,
          title: TEXT.quickDownloadReady,
          message: name,
          tone: "success",
        });
      }
    } catch (err) {
      if (!operation.isCurrent() || err?.name === "AbortError") return;
      const message = normalizeChronologyDownloadError(err.message);
      const name = quickDownloadCameraNames[cameraId] || selectedCameraNames[cameraId] || `${TEXT.camera} ${cameraId}`;
      setDownloadResults((prev) => [...prev, { cameraId, name, status: message }].slice(-12));
      showWorkspaceError(`${name}: ${message}`);
    } finally {
      if (!batch && operation.isCurrent()) setQuickDownloadBusy(false);
    }
  }

  async function startQuickDownloadForAllCameras() {
    if (quickDownloadBusy) return;
    setDownloadChooserOpen(false);
    setDownloadResults([]);
    const session = workspaceSession;
    const generation = workspaceGenerationRef.current;
    const timestamp = quickDownloadTimestamp();
    const snapshot = visibleTiles.map(tile => playbackMapRef.current[tile.id]);
    const queue = quickDownloadCameraIds.map(cameraId => {
      const row = snapshot.find(item => item?.hasVideo && String(item.cameraId) === String(cameraId));
      return { cameraId, timestamp, playback: row ? { ...row } : null };
    });
    setQuickDownloadBusy(true);
    try {
      for (const [index, batch] of queue.entries()) {
        if (index) await new Promise(resolve => setTimeout(resolve, 600));
        if (!isWorkspaceCurrent(session, generation)) return;
        await startQuickDownloadForCamera(batch.cameraId, { notify: false, batch });
      }
    } finally {
      if (isWorkspaceCurrent(session, generation)) setQuickDownloadBusy(false);
    }
  }

  function revealFullscreenControls(autoHide = true) {
    setFullscreenControlsVisible(true);
    if (fullscreenControlsTimerRef.current) {
      clearTimeout(fullscreenControlsTimerRef.current);
      fullscreenControlsTimerRef.current = null;
    }
    if (autoHide && playRequested) {
      fullscreenControlsTimerRef.current = setTimeout(() => {
        setFullscreenControlsVisible(false);
        fullscreenControlsTimerRef.current = null;
      }, 5000);
    }
  }

  function hideFullscreenControls() {
    if (fullscreenControlsTimerRef.current) {
      clearTimeout(fullscreenControlsTimerRef.current);
      fullscreenControlsTimerRef.current = null;
    }
    setFullscreenControlsVisible(false);
  }

  async function handleRecordingJump(direction) {
    const ids = () => [...new Set(tilesRef.current.map(tile => String(tile.cameraId || "")).filter(Boolean))].sort().join(",");
    const cameras = ids();
    const position = currentTsRef.current;
    if (!cameras || !position || recordingJumpRef.current) return;
    const previous = direction === "previous";
    const actionId = seekActionIdRef.current;
    const generation = workspaceGenerationRef.current;
    const request = new AbortController();
    const isCurrent = () => recordingJumpRef.current === request && seekActionIdRef.current === actionId
      && isWorkspaceCurrent(workspaceSession, generation) && ids() === cameras;
    recordingJumpRef.current = request;
    setRecordingJumpDirection(direction);
    const timer = setTimeout(() => request.abort(), 10000);
    try {
      const params = new URLSearchParams({ camera_ids: cameras, [previous ? "before" : "after"]: formatProductTimestampParam(position) });
      const result = await apiFetch(`/chronology/${direction}-recording?${params}`, { signal: request.signal });
      if (!isCurrent() || request.signal.aborted) return;
      if (!result?.[direction]?.timestamp_utc) {
        setOperationToast({ id: `chronology-${direction}-${Date.now()}`, title: previous ? TEXT.noPreviousRecording : TEXT.noNextRecording, tone: "warning" });
        return;
      }
      const boundary = chronologyPlayableBoundary(result[direction].timestamp_utc);
      if (Number.isFinite(boundary.getTime()) && (previous ? boundary < position : boundary >= currentTsRef.current)) {
        await handleTimelineSelect(boundary);
      }
    } catch (_) {
      if (isCurrent()) {
        setOperationToast({ id: `chronology-jump-error-${Date.now()}`, title: TEXT.recordingJumpError, tone: "error" });
      }
    } finally {
      clearTimeout(timer);
      if (recordingJumpRef.current === request) {
        recordingJumpRef.current = null;
        setRecordingJumpDirection(null);
      }
    }
  }

  async function seekBySeconds(seconds) {
    const nextDate = currentTsRef.current
      ? new Date(currentTsRef.current.getTime() + seconds * 1000)
      : getNow();
    const action = startSeekAction();
    const targetTs = formatProductTimestampParam(nextDate);

    setIsPlaying(false);
    setIsTimelinePreviewing(false);
    commitCurrentTimestamp(nextDate);

    const result = await resolvePlaybackForTimestamp(targetTs, false, false, nextDate.getTime());
    if (!result.applied || seekActionIdRef.current !== action.id) {
      return;
    }
    const expectedTileIds = tilesRef.current.map((tile) => tile.id);
    const coordinator = startPlaybackCoordinator({ targetTs, shouldResume: action.shouldResume, expectedTileIds });
    if (!expectedTileIds.length) {
      releasePlaybackCoordinator(coordinator.id, "released");
    }
  }

  async function handleTimelineSelect(nextDate, playIntent, eventSource = null) {
    const action = startSeekAction(playIntent);
    const targetMs = nextDate.getTime();
    const targetTs = formatProductTimestampParam(nextDate);
    const eventTile = eventSource?.playbackRef && tilesRef.current.find(tile => String(tile.cameraId) === eventSource.cameraId);
    // The handoff is consumed once, but its exact recording remains selected
    // at this instant until playback moves or the user makes a different seek.
    const event = eventTile ? { targetMs, tileId: eventTile.id, cameraId: eventSource.cameraId,
      playbackRef: eventSource.playbackRef, ownerSession: workspaceSession, generation: workspaceGenerationRef.current } : null;
    eventPlaybackRef.current = event;
    if (event && action.shouldResume) setEventPreparing(true);

    setIsPlaying(false);
    setIsTimelinePreviewing(false);
    commitCurrentTimestamp(nextDate);

    const result = await resolvePlaybackForTimestamp(targetTs, false, false, targetMs, event).finally(() => {
      if (event && seekActionIdRef.current === action.id) setEventPreparing(false);
    });
    if (!result.applied || seekActionIdRef.current !== action.id) {
      return;
    }
    if (event && (getEventPlaybackAt(targetMs) !== event || !playbackMapRef.current[event.tileId]?.hasVideo)) return;
    const expectedTileIds = tilesRef.current.map((tile) => tile.id);
    const coordinator = startPlaybackCoordinator({ targetTs, shouldResume: action.shouldResume, expectedTileIds });
    if (!expectedTileIds.length) {
      releasePlaybackCoordinator(coordinator.id, "released");
    }
  }

  function handleZoomOut() {
    const currentIndex = ZOOM_KEYS.indexOf(zoomKey);
    setZoomKey(ZOOM_KEYS[Math.max(currentIndex - 1, 0)]);
  }

  function handleZoomIn() {
    const currentIndex = ZOOM_KEYS.indexOf(zoomKey);
    setZoomKey(ZOOM_KEYS[Math.min(currentIndex + 1, ZOOM_KEYS.length - 1)]);
  }

  function changeFullscreenZoom(direction) {
    setFullscreenZoomKey(key => {
      const index = FULLSCREEN_TIMELINE_ZOOM_KEYS.indexOf(key);
      return FULLSCREEN_TIMELINE_ZOOM_KEYS[clamp(index + direction, 0, FULLSCREEN_TIMELINE_ZOOM_KEYS.length - 1)];
    });
  }

  function handleTimelinePreview(nextDate) {
    setIsTimelinePreviewing(true);
    setPreviewTs(nextDate);
    syncFormDateTime(nextDate);
  }

  function handleTimelineDragStart() {
    const action = startSeekAction();
    isScrubbingRef.current = true;
    setIsTimelinePreviewing(true);
    playWasActiveRef.current = action.shouldResume;
    setPreviewTs(currentTsRef.current || getNow());
    if (action.shouldResume) {
      setIsPlaying(false);
    }
  }

  async function handleTimelineDragEnd(nextDate) {
    const action = activeSeekActionRef.current;
    const targetTs = formatProductTimestampParam(nextDate);

    isScrubbingRef.current = false;
    setIsTimelinePreviewing(false);
    commitCurrentTimestamp(nextDate);

    const result = await resolvePlaybackForTimestamp(targetTs, false, false, nextDate.getTime());
    if (!action || !result.applied || seekActionIdRef.current !== action.id) {
      return;
    }
    const expectedTileIds = tilesRef.current.map((tile) => tile.id);
    const coordinator = startPlaybackCoordinator({ targetTs, shouldResume: Boolean(action.shouldResume), expectedTileIds });
    if (!expectedTileIds.length) {
      releasePlaybackCoordinator(coordinator.id, "released");
    }
  }


  useEffect(() => {
    async function loadRanges() {
      if (!workspaceSession || !currentTs || !selectedCameraIds.length || isScrubbingRef.current) {
        if (!workspaceSession || !selectedCameraIds.length) {
          rangesInFlightRef.current?.controller.abort();
          rangesInFlightRef.current = null;
          rangesRequestIdRef.current += 1;
          setRangesData({});
          setRangesLoading(false);
          setRangesError(false);
          loadedRangesWindowRef.current = null;
          rangeCoverageRef.current = null;
          failedRangesRef.current = null;
          clearTimeout(rangeRetryTimerRef.current);
        }
        return;
      }

      const hours = ZOOM_HOURS[rangesZoomKey] || 24;
      const spanMs = hours * 3600 * 1000;
      const halfMs = spanMs / 2;
      const centerMs = currentTs.getTime();
      const fromMs = centerMs - halfMs;
      const toMs = centerMs + halfMs;
      const loaded = loadedRangesWindowRef.current;
      const desired = { fromMs, toMs, zoomKey: rangesZoomKey, cameraKey: selectedCameraKey };
      if (timelineRangeWindowCovers(rangesInFlightRef.current, desired)) return;
      if (rangesInFlightRef.current) {
        rangesInFlightRef.current.controller.abort();
        rangesInFlightRef.current = null;
        rangesRequestIdRef.current += 1;
      }
      if (!timelineRangesNeedReload(loaded, desired, Date.now())) {
        setRangesLoading(false);
        return;
      }
      const failed = failedRangesRef.current;
      if (timelineRangeWindowCovers(failed, desired) && Date.now() < failed.retryAt) return;
      clearTimeout(rangeRetryTimerRef.current);
      const requestId = ++rangesRequestIdRef.current;
      const controller = new AbortController();
      let deadlineExpired = false;
      const deadline = setTimeout(() => { deadlineExpired = true; controller.abort(); }, 10_000);
      const padded = { ...timelineRangeWindow(centerMs, spanMs), zoomKey: rangesZoomKey, cameraKey: selectedCameraKey };
      const plan = timelineRangeFetchPlan(loaded, padded, Date.now());
      const window = { ...plan.window, controller };
      rangesInFlightRef.current = window;
      const hasCurrentData = loaded?.cameraKey === selectedCameraKey;

      try {
        setRangesLoading(!timelineRangeWindowCovers(loaded, desired));
        if (!hasCurrentData) { rangeCoverageRef.current = null; setRangesData({}); setRangesError(false); }
        const fetchInterval = interval => apiFetch(
          `/chronology/ranges?camera_ids=${selectedCameraKey}&from=${encodeURIComponent(formatProductTimestampParam(new Date(interval.fromMs)))}&to=${encodeURIComponent(formatProductTimestampParam(new Date(interval.toMs)))}`,
          { signal: controller.signal }
        );
        let response = await fetchInterval(plan.request);
        let fetchedAt = Date.now();

        if (requestId !== rangesRequestIdRef.current) return;
        if (plan.previous) {
          if (plan.previous.response.timezone?.id !== response?.timezone?.id) {
            response = await fetchInterval(padded);
            if (requestId !== rangesRequestIdRef.current) return;
            Object.assign(window, padded);
            fetchedAt = Date.now();
          } else {
            response = mergeTimelineRangeResponses(plan.previous.response, response);
            fetchedAt = plan.previous.fetchedAt;
          }
        }

        rangeCoverageRef.current = archiveRangeCoverage(response, window, fetchedAt);
        failedRangesRef.current = null;
        setRangesData(response?.items || {});
        setRangesError(false);
        loadedRangesWindowRef.current = {
          fromMs: window.fromMs,
          toMs: window.toMs,
          fetchedAt,
          response,
          complete: selectedCameraIds.every(id => response?.items?.[id]?.coverage_complete === true),
          zoomKey: rangesZoomKey,
          cameraKey: selectedCameraKey,
        };
      } catch (_) {
        if (requestId !== rangesRequestIdRef.current || (controller.signal.aborted && !deadlineExpired)) return;
        rangeCoverageRef.current = null;
        setRangesError(true);
        const { controller: _discard, ...requested } = window;
        const retry = timelineRangeRetry(failedRangesRef.current, requested, Date.now());
        failedRangesRef.current = retry;
        rangeRetryTimerRef.current = setTimeout(() => setRangeRetryRevision(value => value + 1), Math.max(0, retry.retryAt - Date.now()));
      } finally {
        clearTimeout(deadline);
        if (requestId === rangesRequestIdRef.current) {
          rangesInFlightRef.current = null;
          setRangesLoading(false);
        }
      }
    }

    loadRanges();
  }, [workspaceSession, currentTs, rangesZoomKey, selectedCameraKey, rangeRetryRevision]);

  useEffect(() => {
    function handleKeyDown(event) {
      if (event.defaultPrevented) return;
      if (event.key === "Escape") {
        if (fullscreenTileId) exitTileFullscreen();
        else if (isSystemFullscreen) exitSystemFullscreen();
      }
      const tagName = String(event.target?.tagName || "").toLowerCase();
      const isEditableTarget =
        ["button", "input", "select", "textarea", "a"].includes(tagName) ||
        Boolean(event.target?.isContentEditable);
      if (fullscreenTileId && event.key === " " && !isEditableTarget) {
        event.preventDefault();
        if (event.repeat || (!playRequested && !selectedCameraIds.length)) return;
        if (playRequested) {
          handlePause();
        } else {
          handlePlay();
        }
        revealFullscreenControls(false);
      }
    }

    window.addEventListener("keydown", handleKeyDown);
    return () => window.removeEventListener("keydown", handleKeyDown);
  }, [fullscreenTileId, playRequested, isSystemFullscreen, selectedCameraIds.length]);

  useEffect(() => {
    if (!fullscreenTileId) {
      if (fullscreenControlsTimerRef.current) {
        clearTimeout(fullscreenControlsTimerRef.current);
        fullscreenControlsTimerRef.current = null;
      }
      setFullscreenControlsVisible(true);
      return undefined;
    }

    revealFullscreenControls(true);
    return () => {
      if (fullscreenControlsTimerRef.current) {
        clearTimeout(fullscreenControlsTimerRef.current);
        fullscreenControlsTimerRef.current = null;
      }
    };
  }, [fullscreenTileId, playRequested]);

  useEffect(() => {
    document.body.classList.toggle("chronologySystemFullscreenBody", isSystemFullscreen);
    return () => document.body.classList.remove("chronologySystemFullscreenBody");
  }, [isSystemFullscreen]);

  useEffect(() => {
    if (!isSystemFullscreen || !timelinePanelRef.current) return undefined;
    let frameId = 0;

    function syncTimelineTabPosition() {
      if (frameId) cancelAnimationFrame(frameId);
      frameId = requestAnimationFrame(() => {
        frameId = 0;
        const panel = timelinePanelRef.current;
        const centerLine = panel?.querySelector(".chronologyTimelineCenterLine");
        if (!panel || !centerLine) return;
        const panelRect = panel.getBoundingClientRect();
        const lineRect = centerLine.getBoundingClientRect();
        if (!panelRect.width || !lineRect.width) return;
        const lineCenter = lineRect.left + lineRect.width / 2 - panelRect.left;
        panel.style.setProperty("--chronology-timeline-tab-left", `${lineCenter}px`);
      });
    }

    syncTimelineTabPosition();
    window.addEventListener("resize", syncTimelineTabPosition);
    const resizeObserver = typeof ResizeObserver !== "undefined" ? new ResizeObserver(syncTimelineTabPosition) : null;
    resizeObserver?.observe(timelinePanelRef.current);

    return () => {
      if (frameId) cancelAnimationFrame(frameId);
      window.removeEventListener("resize", syncTimelineTabPosition);
      resizeObserver?.disconnect();
    };
  }, [isSystemFullscreen, isTimelineCollapsed, timelineTs?.getTime?.(), selectedCameraKey]);

  useEffect(() => {
    function handleFullscreenChange() {
      const fullscreenElement = document.fullscreenElement;
      if (!fullscreenElement) {
        const returnState = tileFullscreenReturnStateRef.current;
        tileFullscreenReturnStateRef.current = null;
        fullscreenModeRef.current = null;
        if (returnState) setIsSidebarCollapsed(returnState.isSidebarCollapsed);
        setIsSystemFullscreen(false);
        setIsTimelineCollapsed(false);
        setFullscreenTileId(null);
        setFullscreenControlsVisible(true);
        return;
      }
      if (fullscreenElement === shellRef.current) {
        const tileMode = fullscreenModeRef.current === "tile";
        setIsSystemFullscreen(!tileMode);
        if (!tileMode) setFullscreenTileId(null);
        return;
      }
    }

    document.addEventListener("fullscreenchange", handleFullscreenChange);
    return () => document.removeEventListener("fullscreenchange", handleFullscreenChange);
  }, []);

  async function enterSystemFullscreen() {
    tileFullscreenReturnStateRef.current = null;
    fullscreenModeRef.current = "workspace";
    setFullscreenTileId(null);
    setIsSystemFullscreen(true);
    setIsSidebarCollapsed(false);
    setIsTimelineCollapsed(false);
    try {
      await shellRef.current?.requestFullscreen?.();
    } catch (_) {}
  }

  async function exitSystemFullscreen() {
    tileFullscreenReturnStateRef.current = null;
    fullscreenModeRef.current = null;
    setIsSystemFullscreen(false);
    setIsTimelineCollapsed(false);
    if (document.fullscreenElement) {
      try {
        await document.exitFullscreen?.();
      } catch (_) {}
    }
  }

  const recordingJumpButtons = (className) => ["previous", "next"].map((direction) => {
    const previous = direction === "previous";
    const label = previous ? TEXT.previousRecording : TEXT.nextRecording;
    return (
      <button key={direction} type="button" className={`${className} chronologyRecordingJumpButton`}
        onClick={() => handleRecordingJump(direction)} disabled={recordingJumpDirection !== null || !selectedCameraIds.length}
        aria-busy={recordingJumpDirection === direction} title={label} aria-label={label}>
        <ChronologyRecordingJumpIcon previous={previous} />
      </button>
    );
  });

  const timelineToolbar = (
    <div className="chronologyToolbar">
      <div className="chronologySeekGroup">
        <ProductDateTimeField mode="datetime" shortYear value={normalizeTargetTs()} zone={productTimezone}
          className="chronologyMomentField" inputClassName="chronologyMomentInput"
          disabled={!formClockReady}
          placeholder="dd.mm.yy hh:mm:ss"
          data-chronology-moment
          title={isTimelinePreviewing ? TEXT.previewTime : TEXT.currentTime}
          onValidity={valid => setInvalidDate(!valid)}
          onPending={pending => { if (pending) formEditRevisionRef.current += 1; }}
          onChange={editFindMoment} onEnter={result => handleFind(result.next)}/>
        <button type="button" className="chronologyPrimaryButton" disabled={!formClockReady || invalidDate} onClick={handleFind}>
          {TEXT.find}
        </button>
      </div>
      <div className="chronologyTransportGroup">
        <div className="chronologyActionWithHelp" ref={downloadChooserRef}>
          <button
            type="button"
            className="chronologyIconButton chronologyDownloadButton"
            onClick={handleQuickDownload}
            disabled={!quickDownloadCameraIds.length || quickDownloadBusy}
            aria-label={TEXT.quickDownload}
            aria-describedby="chronology-download-help"
          >
            <ChronologyDownloadIcon />
          </button>
          <span className="chronologyHelpTooltip" id="chronology-download-help" role="tooltip">
            <strong>{TEXT.quickDownload}</strong>
            {quickDownloadCameraIds.length > 1 ? TEXT.quickDownloadChooseHelp : TEXT.quickDownloadHelp}
          </span>
          {downloadChooserOpen ? (
            <div className="chronologyDownloadChooser" role="menu">
              <div className="chronologyDownloadChooserTitle">{TEXT.quickDownloadChoose}</div>
              {quickDownloadCameraIds.map((cameraId) => (
                <button
                  key={cameraId}
                  type="button"
                  className="chronologyDownloadChoice"
                  onClick={() => startQuickDownloadForCamera(cameraId)}
                  disabled={quickDownloadBusy}
                  role="menuitem"
                >
                  {quickDownloadCameraNames[cameraId] || `${TEXT.camera} ${cameraId}`}
                </button>
              ))}
              <button
                type="button"
                className="chronologyDownloadChoice strong"
                onClick={startQuickDownloadForAllCameras}
                disabled={quickDownloadBusy}
                role="menuitem"
              >
                {TEXT.allCameras}
              </button>
              {downloadResults.length ? (
                <div className="chronologyDownloadResults">
                  {downloadResults.map((item, index) => (
                    <div key={`${item.cameraId}-${index}`}>
                      <span>{item.name}</span>
                      <strong>{item.status}</strong>
                    </div>
                  ))}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
        <div className="chronologyActionWithHelp">
          <button
            type="button"
            className="chronologyIconButton chronologyEvidenceButton"
            onClick={openExportModal}
            disabled={!canExport || exportBusy}
            aria-label={TEXT.exportEvidence}
            aria-describedby="chronology-clip-help"
          >
            <ChronologyScissorsIcon />
          </button>
          <span className="chronologyHelpTooltip" id="chronology-clip-help" role="tooltip">
            <strong>{TEXT.exportEvidence}</strong>
            {TEXT.exportEvidenceHelpShort}
          </span>
        </div>
        <button type="button" className="chronologyIconButton" onClick={() => seekBySeconds(-10)} title={TEXT.back10} aria-label={TEXT.back10}>-10</button>
        <button
          type="button"
          className={`chronologyIconButton chronologyPlayButton ${playButtonState}`}
          onClick={(event) => { acknowledgePlay(event); handlePlay(); }}
          title={TEXT.play}
          aria-label={TEXT.play}
          aria-pressed={playRequested}
          aria-busy={playPending}
        ><span className="chronologyPlayGlyph" aria-hidden="true">{"\u25b6"}</span></button>
        <button type="button" className="chronologyIconButton" onClick={handlePause} title={TEXT.pause} aria-label={TEXT.pause}>{"\u275a\u275a"}</button>
        <button type="button" className="chronologyIconButton" onClick={() => seekBySeconds(10)} title={TEXT.forward10} aria-label={TEXT.forward10}>+10</button>
        {recordingJumpButtons("chronologyIconButton")}
      </div>

      <div className="chronologySpeedGroup">
        {SPEED_OPTIONS.map((item) => (
          <button
            key={item.value}
            type="button"
            className={`chronologySpeedButton ${speed === item.value ? "active" : ""}`}
            aria-pressed={speed === item.value}
            onClick={() => setSpeed(item.value)}
          >
            {item.label}
          </button>
        ))}
      </div>
    </div>
  );

  return (
    <Layout className="chronologyLayout">
      <div
        ref={shellRef}
        className={`chronologyShell ${isSystemFullscreen ? "systemFullscreen" : ""} ${isSidebarCollapsed ? "sidebarCollapsed" : "sidebarOpen"} ${isTimelineCollapsed && !exportPreview ? "timelineCollapsed" : "timelineOpen"}`}
        data-chronology-fullscreen-active={isSystemFullscreen ? "true" : "false"}
        data-chronology-sidebar-collapsed={isSidebarCollapsed ? "true" : "false"}
        data-chronology-timeline-collapsed={isTimelineCollapsed ? "true" : "false"}
        data-workspace-layout-mode={layoutMode}
      >
        <OperationToast toast={operationToast} onClose={() => setOperationToast(null)} />
        <WorkspaceGridChoice choice={workspaceLayout.choice} dismiss={workspaceLayout.dismiss} />
        {canUseEventFeed && eventFeedView === "closed" && (fullscreenTileId || (isSystemFullscreen && isSidebarCollapsed)) &&
          <EventFeedTrigger className="eventFeedViewerTrigger eventFeedChronologyTrigger" open={false} onClick={toggleEventFeed}/>}
        {isSystemFullscreen ? (
          <button
            type="button"
            className="chronologySidebarTab"
            title={isSidebarCollapsed ? TEXT.expandSidebar : TEXT.collapseSidebar}
            aria-label={isSidebarCollapsed ? TEXT.expandSidebar : TEXT.collapseSidebar}
            onClick={() => setIsSidebarCollapsed((value) => !value)}
          >
            {isSidebarCollapsed ? "\u203a" : "\u2039"}
          </button>
        ) : null}
        {sidebarDragPreview ? (
          <div
            className={`chronologySidebarDragGhost ${sidebarDragPreview.mode}`}
            style={{ left: sidebarDragPreview.x, top: sidebarDragPreview.y }}
            aria-hidden="true"
          >
            <div className="chronologySidebarDragGhostName">{sidebarDragPreview.label}</div>
            {sidebarDragPreview.meta ? <div className="chronologySidebarDragGhostMeta">{sidebarDragPreview.meta}</div> : null}
          </div>
        ) : null}
        <aside className="chronologyCameraPanel" data-sidebar-camera-panel aria-hidden={isSystemFullscreen && isSidebarCollapsed}>
          <div className="chronologyPanelHeader workspaceGridHeader">
            <div className="chronologyPanelTitle">{TEXT.cameras}</div>
            <WorkspaceColumnButtons mode={layoutMode} onSelect={workspaceLayout.grid}
              buttonClass="chronologyAlignButton" disabled={!workspaceLayoutReady || !visibleTiles.length} />
            {canUseEventFeed && <EventFeedTrigger open={eventFeedView === "expanded"} onClick={toggleEventFeed}/>}
          </div>
            <div className="chronologyPanelActions">
              <button
                type="button"
                className="chronologyAlignButton"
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
                className="chronologyAlignButton"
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
                className="chronologyAlignButton"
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
                className="chronologyAlignButton chronologyFrameAlignButton"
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
                className="chronologyAlignButton chronologyFullscreenButton"
                onClick={isSystemFullscreen ? exitSystemFullscreen : enterSystemFullscreen}
                title={isSystemFullscreen ? TEXT.exitFullscreen : TEXT.enterFullscreen}
                aria-label={isSystemFullscreen ? TEXT.exitFullscreen : TEXT.enterFullscreen}
                data-workspace-action="fullscreen"
              >
                <svg viewBox="0 0 24 24" aria-hidden="true"><path d={isSystemFullscreen ? "M3 8h5V3m8 0v5h5M3 16h5v5m8 0v-5h5" : "M8 3H3v5m13-5h5v5M3 16v5h5m13-5v5h-5"} /></svg>
              </button>
            </div>
          <div className="chronologyCameraList" data-sidebar-camera-list data-sidebar-previewing={Boolean(sidebarDragPreview)}>
            {orderedCameras.map((camera, index) => {
              const dropParts = sidebarDropParts(sidebarDropTargetCameraId);
              const isDropTarget = dropParts.cameraId === String(camera.id);
              return (
              <Fragment key={camera.id}>
              {camera.deleted && !orderedCameras[index - 1]?.deleted ? <div className="chronologyArchivedDivider" role="separator" aria-label={t("chronologyArchive.retainedCameras")}><span>{t("chronologyArchive.retainedCameras")}</span></div> : null}
              <div
                key={camera.id}
                className={`chronologyCameraItem ${draggedSidebarCameraId === String(camera.id) ? "isReorderDragging" : ""}`}
                style={{ "--sidebar-insertion-offset": `${sidebarDragPreview?.offsets?.[String(camera.id)] ?? 0}px` }}
                tabIndex={0} role="group" aria-label={camera.name} aria-keyshortcuts="ArrowUp ArrowDown"
                data-sidebar-camera-row={String(camera.id)}
                data-touch-add-path="double-tap-card"
                data-sidebar-reorder-dragging={draggedSidebarCameraId === String(camera.id) ? "true" : "false"}
                data-sidebar-reorder-drop-target={isDropTarget ? "true" : "false"}
                data-sidebar-reorder-drop-position={isDropTarget ? dropParts.position : ""}
                data-sidebar-pointer-drag-mode={draggedSidebarCameraId === String(camera.id) ? sidebarPointerDragMode : ""}
                {...sidebarCameraHandlers(camera)}
              >
                <div className="chronologyCameraName">{camera.name}{camera.deleted ? <span className="chronologyDeletedLabel"> ({t("chronologyArchive.deleted")})</span> : null}</div>
                <button type="button" className="workspaceSidebarDragHandle" data-sidebar-drag-handle="true" title="Перетащить камеру" aria-label={`Перетащить камеру: ${camera.name}`} onKeyDown={(event) => sidebarCameraHandleKeyDown(event, camera.id)}>⠿</button>
                <div className="chronologyCameraMeta">{camera.deleted ? t("chronologyArchive.archiveOnly") : `${camera.host}:${camera.port}`}</div>
              </div>
              </Fragment>
              );
            })}
          </div>
        </aside>

        <section className="chronologyMain">
          <div className="chronologyTimelinePanel" ref={timelinePanelRef}>
            {isSystemFullscreen ? (
              <button
                type="button"
                className="chronologyTimelineTab"
                title={isTimelineCollapsed ? TEXT.expandTimeline : TEXT.collapseTimeline}
                aria-label={isTimelineCollapsed ? TEXT.expandTimeline : TEXT.collapseTimeline}
                onClick={() => setIsTimelineCollapsed((value) => !value)}
              >
                {isTimelineCollapsed ? "\u25be" : "\u25b4"}
              </button>
            ) : null}

            <div className="chronologyTimelineWrap">
              <ChronologyTimeline
                toolbar={timelineToolbar}
                currentClock={timelineClock}
                currentTs={timelineTs}
                committedTs={currentTs}
                productTimezone={productTimezone}
                zoomKey={zoomKey}
                onZoomOut={handleZoomOut}
                onZoomIn={handleZoomIn}
                onPreviewTime={handleTimelinePreview}
                onDragStart={handleTimelineDragStart}
                onDragEnd={handleTimelineDragEnd}
                onSelectTime={handleTimelineSelect}
                rangesByCamera={exportPreview ? (exportPreviewData?.key === exportWindowKey && exportPreviewData?.data) || rangesData : rangesData}
                selectedCameraIds={selectedCameraIds}
                cameraNames={selectedCameraNames}
                currentTimeLabel={timelineLabel}
                committedTimeLabel={committedLabel}
                isPreviewing={isTimelinePreviewing}
                rangesLoading={exportPreview ? exportPreviewData?.key !== exportWindowKey && Boolean(exportWindowKey) : rangesLoading}
                rangesError={exportPreview ? exportPreviewData?.key === exportWindowKey && exportPreviewData.error : rangesError}
                exportPreview={exportPreview}
                exportCameraIds={exportSelection?.cameraIds}
                compact
              />
            </div>
          </div>

          <div
            ref={workspaceRef}
            className={`chronologyWorkspace ${dragState || resizeState ? "isEditing" : ""}`}
            data-workspace-scroll-columns={columnGrid || undefined}
            onDragOver={(event) => {
              event.preventDefault();
              event.dataTransfer.dropEffect = event.dataTransfer.types.includes(CHRONOLOGY_CAMERA_DROP_MIME) ? "copy" : "none";
            }}
            onDrop={handleDrop}
          >
            {!visibleTiles.length ? (
              <div className="chronologyEmpty">
                <div className="chronologyEmptyTitle">{TEXT.empty}</div>
              </div>
            ) : null}

            {visibleTiles.map((tile) => {
              const camera = cameraMap.get(String(tile.cameraId));
              const tileFullscreen = fullscreenTileId === tile.id;
              const playback = playbackMap[tile.id] || {
                hasVideo: false,
                cameraId: null,
                relPath: null,
                offsetSec: 0,
                playbackKey: `${tile.id}-initial`,
              };

              return (
                <Fragment key={tile.id}>
                {columnGrid && tileFullscreen ? <div className="workspaceColumnGridSpacer" aria-hidden="true" /> : null}
                <div
                  ref={(node) => {
                    if (node) tileRefs.current.set(tile.id, node);
                    else tileRefs.current.delete(tile.id);
                  }}
                  data-chronology-tile-id={tile.id}
                  className={`chronologyTile ${fullscreenTileId === tile.id ? "fullscreen" : ""}`}
                  style={tileFullscreen ? { zIndex: 4000 } : columnGrid ? undefined : {
                    left: `${tile.xPct * 100}%`, top: `${tile.yPct * 100}%`,
                    width: `${tile.wPct * 100}%`, height: `${tile.hPct * 100}%`, zIndex: tile.z || 2,
                  }}
                  onPointerDown={(event) => startMove(event, tile)}
                  onPointerUpCapture={(event) => handleTileSurfacePointerUp(event, tile.id)}
                  onDoubleClickCapture={async (event) => {
                    if (event.target?.closest?.("button, select, input, textarea, a, [data-video-zoom-surface]")) return;
                    event.stopPropagation();
                    await toggleTileFullscreen(tile.id);
                  }}
                >
                  <div className="chronologyTileBar">
                    <div className="workspaceFrameName">
                      {frameLayoutActive && camera && !camera.deleted && !eventViewRef.current && <FramePriorityButton
                        name={camera?.name || TEXT.camera}
                        selected={framePriorityCameraId === String(tile.cameraId)}
                        onToggle={() => toggleFramePriority(tile.cameraId)}
                        t={t}
                      />}
                      <div className="chronologyTileTitle">{camera?.name || TEXT.camera}</div>
                    </div>
                    <button
                      type="button"
                      className="chronologyTileButton"
                      title={TEXT.close}
                      aria-label={TEXT.close}
                      onPointerDown={(event) => event.stopPropagation()}
                      onClick={() => removeTile(tile.id)}
                    >
                      {"\u00d7"}
                    </button>
                  </div>

                  <div
                    ref={(node) => {
                      if (node) tileVideoRefs.current.set(tile.id, node);
                      else tileVideoRefs.current.delete(tile.id);
                    }}
                    data-chronology-tile-video-id={tile.id}
                    className={`chronologyTileVideo ${fullscreenTileId === tile.id ? "tileFullscreenVideo" : ""} ${fullscreenControlsVisible ? "controlsVisible" : "controlsHidden"}`}
                    tabIndex={fullscreenTileId === tile.id ? 0 : undefined}
                    onMouseMove={() => {
                      if (fullscreenTileId === tile.id && !isScrubbingRef.current) revealFullscreenControls(true);
                    }}
                    onPointerUp={(event) => handleTileSurfacePointerUp(event, tile.id)}
                  >
                    {camera ? (
                      <ArchiveTilePlayer
                        playback={playback}
                        speed={speed}
                        isPlaying={isPlaying && playbackCoordinator?.releaseState !== "holding"}
                        allowFullscreen={false}
                        coordination={{
                          operationId: playbackCoordinator?.id || "",
                          releaseState: playbackCoordinator?.releaseState || "released",
                          targetTs: playbackCoordinator?.targetTs || "",
                          targetMs: playbackCoordinator?.targetMs,
                          shouldResume: Boolean(playbackCoordinator?.shouldResume),
                          bufferReserveSeconds: playbackCoordinator?.bufferReserveSeconds || 0.5,
                        }}
                        tileId={tile.id}
                        onTilePlaybackState={handleTilePlaybackState}
                        registerPlaybackTile={registerPlaybackTile}
                        onDesktopDoubleClick={() => toggleTileFullscreen(tile.id)}
                        onTouchDoubleTap={({ zone }) => handleTileVideoTouchDoubleTap(tile.id, zone)}
                      />
                    ) : (
                      <div className="chronologyMissing">{TEXT.missing}</div>
                    )}

                    {fullscreenTileId === tile.id ? (
                      <div className="chronologyFullscreenIdentity" hidden={fullscreenControlsVisible} data-fullscreen-archive-context="true">
                        <strong title={camera?.name || TEXT.camera}>{camera?.name || TEXT.camera}</strong>
                        <span>Архив — {committedLabel}{!playback.hasVideo ? ` — ${TEXT.noArchiveAtTime}` : ""}</span>
                      </div>
                    ) : null}
                    {fullscreenTileId === tile.id ? (
                      <div
                        className="chronologyFullscreenControlsLayer"
                        onPointerDown={(event) => { event.stopPropagation(); revealFullscreenControls(false); }}
                        onPointerUp={(event) => { event.stopPropagation(); if (!isScrubbingRef.current) revealFullscreenControls(true); }}
                        onPointerCancel={() => { if (!isScrubbingRef.current) revealFullscreenControls(true); }}
                        onClick={(event) => event.stopPropagation()}
                        onDoubleClick={(event) => event.stopPropagation()}
                      >
                        {fullscreenControlsVisible ? (
                          <div className="chronologyFullscreenPanel" role="group" aria-label={TEXT.fullscreenControls}>
                            <div className="chronologyFullscreenContext">
                              <div className="chronologyFullscreenCameraName" title={camera?.name || TEXT.camera}>{camera?.name || TEXT.camera}</div>
                              <div className="chronologyFullscreenMeta">
                                <span className={playback.hasVideo ? "isReady" : "isEmpty"}>
                                  {playback.hasVideo ? TEXT.archiveReady : TEXT.noArchiveAtTime}
                                </span>
                              </div>
                            </div>

                            <ChronologyTimeline
                              currentTs={timelineTs}
                              committedTs={currentTs}
                              productTimezone={productTimezone}
                              zoomKey={fullscreenZoomKey}
                              onZoomOut={() => changeFullscreenZoom(-1)}
                              onZoomIn={() => changeFullscreenZoom(1)}
                              onPreviewTime={handleTimelinePreview}
                              onDragStart={() => { revealFullscreenControls(false); handleTimelineDragStart(); }}
                              onDragEnd={handleTimelineDragEnd}
                              onSelectTime={handleTimelineSelect}
                              rangesByCamera={rangesData}
                              selectedCameraIds={[String(tile.cameraId)]}
                              currentTimeLabel={timelineLabel}
                              committedTimeLabel={committedLabel}
                              isPreviewing={isTimelinePreviewing}
                              rangesLoading={rangesLoading}
                              rangesError={rangesError}
                              seekLabel={TEXT.timeContext}
                              compact
                              fullscreen
                            />

                            <div className="chronologyFullscreenActions">
                              <button
                                type="button"
                                className="chronologyFullscreenControlButton"
                                onClick={() => seekBySeconds(-10)}
                                title={TEXT.back10}
                                aria-label={TEXT.back10}
                              >
                                -10
                              </button>
                              <button
                                type="button"
                                className={`chronologyFullscreenControlButton primary chronologyPlayButton ${playButtonState}`}
                                onClick={(event) => {
                                  if (playRequested) handlePause();
                                  else { acknowledgePlay(event); handlePlay(); }
                                }}
                                disabled={!playRequested && !selectedCameraIds.length}
                                title={playRequested ? TEXT.pause : TEXT.play}
                                aria-label={playRequested ? TEXT.pause : TEXT.play}
                                aria-pressed={playRequested}
                                aria-busy={playPending}
                              >
                                <span className="chronologyPlayGlyph" aria-hidden="true">{playRequested ? "\u275a\u275a" : "\u25b6"}</span>
                              </button>
                              <button
                                type="button"
                                className="chronologyFullscreenControlButton"
                                onClick={() => seekBySeconds(10)}
                                title={TEXT.forward10}
                                aria-label={TEXT.forward10}
                              >
                                +10
                              </button>
                              {recordingJumpButtons("chronologyFullscreenControlButton")}
                              <button
                                type="button"
                                className="chronologyFullscreenControlButton"
                                onClick={hideFullscreenControls}
                                title={TEXT.hideFullscreenControls}
                                aria-label={TEXT.hideFullscreenControls}
                              >
                                _
                              </button>
                              <button
                                type="button"
                                className="chronologyFullscreenControlButton danger"
                                onClick={exitTileFullscreen}
                                title={TEXT.exitFullscreen}
                                aria-label={TEXT.exitFullscreen}
                              >
                                {"\u2715"}
                              </button>
                            </div>
                          </div>
                        ) : (
                          <button
                            type="button"
                            className="chronologyFullscreenRevealTab"
                            onClick={() => revealFullscreenControls(false)}
                            title={TEXT.showFullscreenControls}
                            aria-label={TEXT.showFullscreenControls}
                          >
                            {"\u25b4"}
                          </button>
                        )}
                      </div>
                    ) : null}
                  </div>

                  {!columnGrid && ["top-left", "top-right", "bottom-left", "bottom-right"].map((corner) => (
                    <button
                      key={corner}
                      type="button"
                      className={`workspaceResizeHandle chronologyResizeHandle ${corner} ${fullscreenTileId === tile.id ? "hidden" : ""}`}
                      title={TEXT.resize}
                      aria-label={TEXT.resize}
                      onPointerDown={(event) => startResize(event, tile, corner)}
                    />
                  ))}
                </div>
                </Fragment>
              );
            })}
          </div>
        </section>
      {exportModal ? <ArchiveExportDialog draft={exportModal}
        onDraftChange={setExportModal} productTimezone={productTimezone} workspaceRef={workspaceRef} onPreviewChange={setExportSelection}
        onClose={closeExportModal} cameras={exportCameraOptions} initialJob={exportModal.initialJob}
        controller={exportController} formatInput={formatDateTimeLocalInput} source="chronology" /> : null}
      {canUseEventFeed && <EventWorkspaceFeed mode="chronology" view={eventFeedView}
        onViewChange={setEventFeedView} cameras={orderedCameras}
        shownCameraIds={visibleTiles.map(tile => tile.cameraId)} fullscreenRootRef={shellRef}
        onTarget={openWorkspaceEvent}/>}
      </div>
    </Layout>
  );
}
