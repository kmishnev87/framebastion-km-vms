"use client";
import { isArchiveRecoveryHealthy } from "../lib/archivePlaybackRecovery";
import { archivePositionMs, archiveSourceCovers, archiveTargetOffset, archiveTargetReady, archiveBufferedAhead, confirmedArchiveEmpty } from "../lib/archiveGroupPlayback";

import { useCallback, useEffect, useRef, useState } from "react";
import AdaptiveVideoCanvas from "./AdaptiveVideoCanvas";
import VideoZoomPanSurface from "./VideoZoomPanSurface";
import { issueChronologyMediaToken } from "../lib/api";
import { useI18n } from "../lib/i18n";
import useVideoFramePlacement from "../lib/useVideoFramePlacement";
import {
  normalizeVideoDimensions,
  selectCompactVideoRenderMode,
} from "../lib/playbackResolution";

const MEDIA_REFRESH_RETRY_LIMIT = 1;

export default function ArchiveTilePlayer({
  playback,
  speed,
  isPlaying,
  allowFullscreen = true,
  coordination = null,
  tileId = "",
  onTilePlaybackState,
  registerPlaybackTile,
  onDesktopDoubleClick,
  onTouchDoubleTap,
}) {
  const { text } = useI18n();
  const unavailableText = playback?.availabilityStatus === "root_unavailable"
    ? "Том архива сейчас недоступен"
    : playback?.availabilityStatus === "root_unresolved"
      ? "Не удалось определить расположение записи"
      : confirmedArchiveEmpty(playback) ? "Нет записи на это время" : "Запись недоступна";
  const wrapRef = useRef(null);
  const videoRef = useRef(null);
  const heldFrameRef = useRef(null);
  const [heldCamera, setHeldCamera] = useState("");
  const holdRef = useRef(false);
  const releasePaintRef = useRef(0);
  const [holding, setHolding] = useState(false);
  const [presentationSize, setPresentationSize] = useState(null);
  const playIntentRef = useRef(false);
  const playbackRateRef = useRef(1);
  const coordinationRef = useRef(coordination);
  const currentSourceRef = useRef({ playbackKey: "", relPath: "", cameraId: "" });
  const sourceRecoveryRef = useRef(null);
  const latestPlaybackRef = useRef(playback);
  latestPlaybackRef.current = playback;
  const prepareSequenceRef = useRef(0);
  const prepareCancelRef = useRef(null);
  const unsupportedDownloadBusyRef = useRef(false);
  const dimensionProbeTimerRef = useRef(null);
  const [status, setStatus] = useState("idle");
  const [naturalResolution, setNaturalResolution] = useState({ width: 0, height: 0, source: "missing" });
  const [isFullscreen, setIsFullscreen] = useState(false);
  const [zoomActive, setZoomActive] = useState(false);
  const [readyState, setReadyState] = useState(0);
  const [canvasFrame, setCanvasFrame] = useState({
    ready: false,
    generation: "",
    reason: "inactive",
    error: "",
  });

  const coordinatorHolding = coordination?.releaseState === "holding";
  playIntentRef.current = Boolean(isPlaying && !coordinatorHolding);
  playbackRateRef.current = Number(speed || 1);
  coordinationRef.current = coordination;

  const mediaOwner = confirmedArchiveEmpty(playback) ? "" : String(playback?.cameraId || "");
  const ownSize = presentationSize?.owner === mediaOwner ? presentationSize : null;
  const { rect: viewerRect, plan, placement } = useVideoFramePlacement(wrapRef, ownSize);
  const presentationPlan = useRef(null);
  presentationPlan.current = plan;
  const heldFrame = Boolean(mediaOwner && heldCamera === mediaOwner);
  const renderState = selectCompactVideoRenderMode({
    dimensions: ownSize || naturalResolution,
    rect: viewerRect,
    isFullscreen,
    sourceHighResolution: true,
  });
  const compactCanvasRequested = !zoomActive && Boolean(plan);
  // Reopening the same recording must not destroy the painted output. The
  // hold gate below stops draws until the replacement reaches its target.
  const canvasGeneration = mediaOwner;
  const nativeVideoSuppressed =
    compactCanvasRequested &&
    canvasFrame.ready &&
    canvasFrame.generation === canvasGeneration &&
    !canvasFrame.error;
  const paintedCanvasOwner = useRef("");
  paintedCanvasOwner.current = nativeVideoSuppressed ? mediaOwner : "";

  const handleCanvasFrameState = useCallback((next) => {
    const nextFrame = {
      ready: Boolean(next?.ready),
      generation: String(next?.generation || ""),
      reason: next?.reason || "",
      error: next?.error || "",
      mode: next?.mode || "normal",
      qualityTier: next?.qualityTier || "normal",
      ratio: Number.isFinite(next?.ratio) ? next.ratio : null,
    };
    setCanvasFrame((previous) => (
      previous.ready === nextFrame.ready
      && previous.generation === nextFrame.generation
      && previous.reason === nextFrame.reason
      && previous.error === nextFrame.error
      && previous.mode === nextFrame.mode
      && previous.qualityTier === nextFrame.qualityTier
      && previous.ratio === nextFrame.ratio
        ? previous
        : nextFrame
    ));
  }, []);

  const reportTileState = useCallback(
    (state, facts = {}) => {
      const operationId = coordinationRef.current?.operationId || "";
      if (!operationId || !tileId || typeof onTilePlaybackState !== "function") return;
      onTilePlaybackState(tileId, operationId, state, {
        playbackKey: playback?.playbackKey || "",
        relPath: playback?.relPath || "",
        offsetSec: Number(playback?.offsetSec || 0),
        readyState: videoRef.current?.readyState || 0,
        currentTime: Number(videoRef.current?.currentTime || 0),
        positionMs: archivePositionMs(latestPlaybackRef.current, videoRef.current?.currentTime),
        bufferedAheadSeconds: archiveBufferedAhead(videoRef.current),
        remainingSeconds: Number.isFinite(videoRef.current?.duration) ? Math.max(0,videoRef.current.duration-videoRef.current.currentTime) : Infinity,
        speed: playbackRateRef.current,
        ...facts,
      });
    },
    [onTilePlaybackState, playback?.offsetSec, playback?.playbackKey, playback?.relPath, tileId]
  );

  function captureCurrentFrame() {
    const video = videoRef.current, canvas = heldFrameRef.current;
    const owner = currentSourceRef.current.cameraId;
    // The visible filter's canvas remains on screen; never replace it with
    // a raw snapshot. For a native view capture once before removing src.
    if (!owner || holdRef.current || paintedCanvasOwner.current === owner
      || !canvas || !video || video.readyState < 2 || video.seeking || !video.videoWidth || !video.videoHeight) return;
    try {
      const target = presentationPlan.current?.target;
      canvas.width = Math.min(video.videoWidth, target?.width || video.videoWidth);
      canvas.height = Math.min(video.videoHeight, target?.height || video.videoHeight);
      const ctx = canvas.getContext("2d", { alpha: false });
      if (!ctx) return;
      ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
      setHeldCamera(owner);
    } catch (_) { /* The native paused frame remains the safe fallback. */ }
  }

  function cancelHeldRelease() {
    if (releasePaintRef.current) cancelAnimationFrame(releasePaintRef.current);
    releasePaintRef.current = 0;
  }

  function holdPresentation() {
    cancelHeldRelease();
    if (holdRef.current) return;
    captureCurrentFrame();
    holdRef.current = true;
    setHolding(true);
  }

  function resumePresentation(video) {
    holdRef.current = false;
    setHolding(false);
    cancelHeldRelease();
    if (!heldFrameRef.current) return;
    const source = video.currentSrc;
    // At a paused seek the browser may already have submitted the fresh
    // frame, so waiting for a future video-frame callback can hang forever.
    releasePaintRef.current = requestAnimationFrame(() => {
      releasePaintRef.current = 0;
      if (!holdRef.current && video.currentSrc === source && video.readyState >= 2 && !video.seeking) setHeldCamera("");
    });
  }

  useEffect(() => {
    if (!tileId || !registerPlaybackTile) return;
    return registerPlaybackTile(tileId, {
      pause() { captureCurrentFrame(); videoRef.current?.pause(); },
      sample() {
        if (currentSourceRef.current.playbackKey !== latestPlaybackRef.current?.playbackKey) return null;
        if (!videoRef.current?.currentSrc || videoRef.current.readyState < 2 || videoRef.current.seeking) return null;
        return { positionMs: archivePositionMs(latestPlaybackRef.current, videoRef.current?.currentTime) };
      },
    });
  }, [tileId, registerPlaybackTile]);

  function applyNaturalResolution(width, height, source) {
    const normalized = normalizeVideoDimensions(width, height);
    const video = videoRef.current;
    const frameSourceKey = video?.readyState >= 1 && video.currentSrc && video.currentSrc === video.src
      ? currentSourceRef.current.playbackKey : "";
    setNaturalResolution((prev) => {
      if (
        prev.width === normalized.width &&
        prev.height === normalized.height &&
        prev.source === source && prev.frameSourceKey === frameSourceKey
      ) {
        return prev;
      }
      return { ...normalized, source, frameSourceKey };
    });
  }

  function clearDimensionProbe() {
    if (dimensionProbeTimerRef.current) {
      clearTimeout(dimensionProbeTimerRef.current);
      dimensionProbeTimerRef.current = null;
    }
  }

  function sampleVideoDimensions(source = "video") {
    const video = videoRef.current;
    if (!video) return;
    setReadyState(Number(video.readyState || 0));
    if (video.videoWidth && video.videoHeight) {
      applyNaturalResolution(video.videoWidth, video.videoHeight, source);
      const owner = currentSourceRef.current.cameraId;
      if (owner && !holdRef.current && video.currentSrc && video.currentSrc === video.src) {
        const width = video.videoWidth, height = video.videoHeight;
        setPresentationSize(prev => prev?.owner === owner && prev.width === width && prev.height === height
          ? prev : { owner, width, height });
      }
    }
  }

  function startDimensionProbe(source = "probe") {
    clearDimensionProbe();
    let attempts = 0;
    const tick = () => {
      attempts += 1;
      sampleVideoDimensions(source);
      const video = videoRef.current;
      if (video?.videoWidth && video?.videoHeight) return;
      if (attempts < 20) {
        dimensionProbeTimerRef.current = setTimeout(tick, 250);
      }
    };
    tick();
  }

  async function buildMediaUrl(signal, { useBatchGrant = false, windowed = false } = {}) {
    if (!playback?.cameraId || !playback?.relPath) return "";
    const grant = playback.batchGrant;
    const mediaToken = useBatchGrant && grant?.expiresAt > Date.now() + 5000
      ? grant.token : await issueChronologyMediaToken(playback.cameraId, playback.relPath, playback, { signal });
    const params = new URLSearchParams();
    if (playback?.segmentId) params.set("segment_id", String(playback.segmentId));
    if (playback?.archiveRootId) params.set("archive_root_id", playback.archiveRootId);
    if (playback?.playbackRef) params.set("playback_ref", playback.playbackRef);
    if (!params.has("segment_id") && !params.has("playback_ref")) {
      params.set("camera_id", String(playback.cameraId));
      params.set("rel_path", playback.relPath);
    }
    params.set("media_token", mediaToken);
    if (windowed) params.set("browser_window", "true");
    return (
      `/api/chronology/file?${params.toString()}`
    );
  }

  async function handleUnsupportedDownload() {
    if (unsupportedDownloadBusyRef.current) return;

    unsupportedDownloadBusyRef.current = true;
    try {
      const url = await buildMediaUrl();
      const a = document.createElement("a");
      a.href = url;
      a.download = playback?.filename || playback?.relPath?.split(/[\\/]/).pop() || "archive-video";
      document.body.appendChild(a);
      a.click();
      a.remove();
    } catch (_) {
      setStatus("error");
    } finally {
      unsupportedDownloadBusyRef.current = false;
    }
  }

  function safeTargetTimeForVideo(video, value) {
    const next = Math.max(0, Number(value || 0));
    const duration = Number(video?.duration || 0);
    if (Number.isFinite(duration) && duration > 0) {
      return Math.min(next, Math.max(0, duration - 0.01));
    }
    return next;
  }

  function prepareVideoAtTarget({
    targetTime,
    playIntent = playIntentRef.current,
    reason = "prepare",
    timeoutMs = 6000,
  } = {}) {
    prepareCancelRef.current?.();
    const video = videoRef.current;
    if (!video) return;
    const sequence = ++prepareSequenceRef.current;
    const operationId = coordinationRef.current?.operationId || "";
    const target = safeTargetTimeForVideo(video, targetTime);
    let done = false;
    let timer = null;
    let poll = null;
    let previousAhead = -1, lastGrowth = Date.now();
    let bufferCapacity = Infinity;

    const cleanup = () => {
      video.removeEventListener("seeked", complete);
      video.removeEventListener("loadeddata", complete);
      video.removeEventListener("canplay", complete);
      video.removeEventListener("canplaythrough", complete);
      video.removeEventListener("progress", complete);
      video.removeEventListener("error", fail);
      if (timer) clearTimeout(timer);
      if (poll) clearInterval(poll);
      timer = null;
      if (prepareCancelRef.current === cancel) prepareCancelRef.current = null;
    };

    const cancel = () => { done = true; cleanup(); };
    prepareCancelRef.current = cancel;

    const currentOperationMatches = () =>
      sequence === prepareSequenceRef.current &&
      (!operationId || coordinationRef.current?.operationId === operationId);

    const readyEnough = () => archiveTargetReady(video, target, {
      resume: Boolean(coordinationRef.current?.releaseState === "holding" ? coordinationRef.current.shouldResume : playIntentRef.current), speed: playbackRateRef.current,
      reserve: coordinationRef.current?.bufferReserveSeconds || 0.5, capacity: bufferCapacity,
    });

    function complete() {
      if (done) return;
      if (!currentOperationMatches()) { cancel(); return; }
      const ahead=archiveBufferedAhead(video,target);
      if(ahead>previousAhead+0.05){previousAhead=ahead;lastGrowth=Date.now();bufferCapacity=Infinity;}
      // Browsers own native-file buffer limits. A stopped loader (not a slow
      // FETCHING loader) must not make a larger group target impossible.
      if(video.networkState===1 && ahead>=1 && Date.now()-lastGrowth>=1500) bufferCapacity=Math.max(0.5,ahead-0.1);
      if (!readyEnough()) return;
      done = true;
      cleanup();
      resumePresentation(video);
      sampleVideoDimensions(reason);
      try {
        video.playbackRate = Number(playbackRateRef.current || 1);
      } catch (_) {}
      if (playIntentRef.current && !["holding", "cancelled"].includes(coordinationRef.current?.releaseState)) {
        video.play().catch(() => {});
        setStatus("playing");
      } else {
        try {
          video.pause();
        } catch (_) {}
        setStatus("ready");
      }
      reportTileState("ready", { reason, targetTime: target,bufferCapacitySeconds:bufferCapacity });
    }

    function fail() {
      if (done) return;
      if (!currentOperationMatches()) { cancel(); return; }
      done = true;
      cleanup();
      setStatus("error");
      reportTileState("error", { reason, targetTime: target });
    }

    try {
      video.pause();
    } catch (_) {}

    setStatus("loading");
    reportTileState("loading", { reason, targetTime: target });

    video.addEventListener("seeked", complete);
    video.addEventListener("loadeddata", complete);
    video.addEventListener("canplay", complete);
    video.addEventListener("canplaythrough", complete);
    video.addEventListener("progress", complete);
    video.addEventListener("error", fail);
    poll=setInterval(complete,250);

    try {
      // Seek inside the readiness tolerance too; otherwise a paused delta in
      // the old 0.20–0.35 second dead zone could never become ready.
      if (Number.isFinite(target) && Math.abs(Number(video.currentTime || 0) - target) > 0.05) {
        video.currentTime = target;
      }
    } catch (_) {}

    complete();
    if (done) return;
    timer = setTimeout(() => {
      if (done) return;
      if (!currentOperationMatches()) { cancel(); return; }
      if (readyEnough()) {
        complete();
        return;
      }
      setStatus("loading");
      reportTileState("timeout", { reason, targetTime: target });
    }, timeoutMs);
  }

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;

    const hasVideo = Boolean(playback?.hasVideo);
    const cameraId = playback?.cameraId;
    const relPath = playback?.relPath;
    const offsetSec = Number(playback?.offsetSec || 0);
    let cancelled = false;
    let refreshAttempts = 0;
    let recoveryProgressStart = null;
    let stableReadyTimer = null;
    let loadSequence = 0;
    let pendingLoad = null;
    let refreshInFlight = false;
    let refreshWatchdog = null;
    let tokenController = null;
    let tokenTimeout = null;

    function clearRefreshWatchdog() {
      if (refreshWatchdog) {
        clearTimeout(refreshWatchdog);
        refreshWatchdog = null;
      }
    }

    function finishRefreshCycle() {
      clearTimeout(stableReadyTimer);
      refreshInFlight = false;
      clearRefreshWatchdog();
    }

    const hardReset = () => {
      holdPresentation();
      prepareCancelRef.current?.();
      finishRefreshCycle();
      clearDimensionProbe();
      setNaturalResolution({ width: 0, height: 0, source: "missing" });
      setReadyState(0);
      try {
        video.pause();
      } catch (_) {}
      try {
        video.removeAttribute("src");
      } catch (_) {}
      currentSourceRef.current = { playbackKey: "", relPath: "", cameraId: "" };
      try {
        video.load();
      } catch (_) {}
    };

    function updateNaturalResolution() {
      sampleVideoDimensions("video-event");
    }

    function restorePlaybackState(loadState) {
      if (cancelled || !loadState || loadState.sequence !== loadSequence) return;
      finishRefreshCycle();
      updateNaturalResolution();

      prepareVideoAtTarget({
        targetTime: coordinationRef.current?.releaseState === "holding"
          ? archiveTargetOffset(latestPlaybackRef.current, coordinationRef.current?.targetMs) : loadState.targetTime,
        playIntent: loadState.playIntent,
        reason: "source-ready",
      });
      recoveryProgressStart = loadState.targetTime;
      pendingLoad = null;
      if (refreshAttempts > 0) {
        stableReadyTimer = setTimeout(() => {
          if (loadState.sequence === loadSequence) handleHealthyProgress(2000);
        }, 2000);
      }
    }

    async function loadFreshMedia({ preserveTime = false, playIntent = playIntentRef.current, targetTime: requestedTime } = {}) {
      const sequence = loadSequence + 1;
      loadSequence = sequence;
      const targetTime = Number.isFinite(requestedTime) ? Math.max(0, requestedTime)
        : preserveTime ? Number(video.currentTime || 0) : archiveTargetOffset(latestPlaybackRef.current, coordinationRef.current?.releaseState === "holding" ? coordinationRef.current?.targetMs : undefined);
      pendingLoad = {
        sequence,
        targetTime,
        playIntent,
        playbackRate: playbackRateRef.current,
      };
      holdPresentation();
      setNaturalResolution({ width: 0, height: 0, source: "missing" });
      setReadyState(0);
      setStatus("loading");

      tokenController?.abort();
      clearTimeout(tokenTimeout);
      const controller = new AbortController();
      tokenController = controller;
      const timeout = setTimeout(() => controller.abort(), 12000);
      tokenTimeout = timeout;
      try {
        const src = await buildMediaUrl(controller.signal, { useBatchGrant: refreshAttempts === 0, windowed: true });
        if (cancelled || sequence !== loadSequence) return;
        currentSourceRef.current = {
          playbackKey: playback?.playbackKey || "",
          relPath: relPath || "",
          cameraId: cameraId || "",
        };
        video.src = src;
        video.load();
      } catch (_) {
        if (!cancelled && sequence === loadSequence) {
          pendingLoad = null;
          finishRefreshCycle();
          hardReset();
          setStatus("error");
          reportTileState("error", { reason: "media-token" });
        }
      } finally {
        clearTimeout(timeout);
        if (tokenTimeout === timeout) tokenTimeout = null;
        if (tokenController === controller) tokenController = null;
      }
    }

    function retryWithFreshMedia() {
      if (refreshInFlight) return;
      if (cancelled || refreshAttempts >= MEDIA_REFRESH_RETRY_LIMIT) {
        pendingLoad = null;
        const failure = [3, 4].includes(Number(video.error?.code)) ? "unsupported" : "error";
        hardReset();
        setStatus(failure);
        reportTileState(failure, { reason: "refresh-exhausted" });
        return;
      }
      refreshAttempts += 1;
      refreshInFlight = true;
      clearRefreshWatchdog();
      refreshWatchdog = setTimeout(() => {
        if (cancelled || !refreshInFlight) return;
        pendingLoad = null;
        hardReset();
        setStatus("error");
        reportTileState("error", { reason: "refresh-timeout" });
      }, 20000);
      loadFreshMedia({
        preserveTime: true,
        playIntent: playIntentRef.current || !video.paused,
      });
    }

    if (!hasVideo || !cameraId || !relPath) {
      hardReset();
      if (confirmedArchiveEmpty(playback)) {
        setHeldCamera("");
        setStatus("empty");
        reportTileState("empty", { reason: "no-archive" });
      } else {
        const next = playback?.lookupState === "error" ? "error" : "loading";
        setStatus(next);
        reportTileState(next, { reason: "archive-lookup" });
      }
      return;
    }

    const handleLoaded = () => {
      updateNaturalResolution();
      startDimensionProbe("loaded-media-probe");
      restorePlaybackState(pendingLoad);
    };

    const handleError = () => {
      retryWithFreshMedia();
    };
    const handleHealthyProgress = (stableReadyMs = 0) => {
      if (cancelled || pendingLoad || refreshInFlight) return;
      if (isArchiveRecoveryHealthy(video, recoveryProgressStart, typeof stableReadyMs === "number" ? stableReadyMs : 0)) {
        clearTimeout(stableReadyTimer);
        refreshAttempts = 0;
        recoveryProgressStart = null;
      }
      reportTileState("progress");
    };

    hardReset();
    reportTileState("loading", { reason: "source-load", offsetSec });

    video.addEventListener("loadedmetadata", handleLoaded);
    video.addEventListener("loadeddata", handleLoaded);
    video.addEventListener("canplay", handleLoaded);
    video.addEventListener("playing", handleLoaded);
    video.addEventListener("resize", handleLoaded);
    video.addEventListener("error", handleError);
    video.addEventListener("timeupdate", handleHealthyProgress);

    const handleStalledMedia = () => {
      if (video.paused && coordinationRef.current?.releaseState !== "holding") return;
      if (!archiveTargetReady(video, Number(video.currentTime || 0), { resume: true, speed: playbackRateRef.current })) {
        captureCurrentFrame();
        reportTileState("buffering", { reason: "waiting-for-data" });
      }
    };
    const handleEnded = () => reportTileState("boundary", {
      targetMs: latestPlaybackRef.current?.sourceEndMs,
      reason: "next-recording",
    });

    video.addEventListener("stalled", handleStalledMedia);
    video.addEventListener("waiting", handleStalledMedia);
    video.addEventListener("ended", handleEnded);

    const recovery = {
      isLoading: () => Boolean(pendingLoad),
      ensureMedia({ targetTime, playIntent = false }) {
        if (cancelled) return;
        if (pendingLoad) {
          pendingLoad.targetTime = Math.max(0, Number(targetTime || 0));
          pendingLoad.playIntent = playIntent;
          return;
        }
        // A new user operation gets a fresh bounded attempt. It does not start
        // an automatic retry loop or remount a healthy source on every seek.
        refreshAttempts = 0;
        finishRefreshCycle();
        loadFreshMedia({ targetTime, playIntent });
      },
    };
    sourceRecoveryRef.current = recovery;

    loadFreshMedia();

    return () => {
      cancelled = true;
      tokenController?.abort();
      clearTimeout(tokenTimeout);
      if (sourceRecoveryRef.current === recovery) sourceRecoveryRef.current = null;
      prepareCancelRef.current?.();
      pendingLoad = null;
      loadSequence += 1;
      finishRefreshCycle();
      video.removeEventListener("loadedmetadata", handleLoaded);
      video.removeEventListener("loadeddata", handleLoaded);
      video.removeEventListener("canplay", handleLoaded);
      video.removeEventListener("playing", handleLoaded);
      video.removeEventListener("resize", handleLoaded);
      video.removeEventListener("error", handleError);
      video.removeEventListener("timeupdate", handleHealthyProgress);
      video.removeEventListener("stalled", handleStalledMedia);
      video.removeEventListener("waiting", handleStalledMedia);
      video.removeEventListener("ended", handleEnded);
      clearDimensionProbe();
    };
  }, [playback?.playbackKey]);

  useEffect(() => () => { prepareCancelRef.current?.(); cancelHeldRelease(); }, []);

  useEffect(() => {
    function handleFullscreenChange() {
      const fullscreenElement = document.fullscreenElement;
      const wrap = wrapRef.current;
      setIsFullscreen(Boolean(fullscreenElement && (
        fullscreenElement === wrap ||
        fullscreenElement.contains?.(wrap) ||
        wrap?.contains(fullscreenElement)
      )));
    }
    document.addEventListener("fullscreenchange", handleFullscreenChange);
    handleFullscreenChange();
    return () => document.removeEventListener("fullscreenchange", handleFullscreenChange);
  }, []);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;
    try {
      video.playbackRate = Number(speed || 1);
    } catch (_) {}
  }, [speed]);

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return;

    if (status === "ready" || status === "playing") {
      if (isPlaying && !coordinatorHolding) {
        try {
          video.playbackRate = Number(speed || 1);
        } catch (_) {}
        video.play().catch(() => {});
        setStatus("playing");
      } else {
        try {
          video.pause();
        } catch (_) {}
        setStatus("ready");
      }
    }
  }, [coordinatorHolding, isPlaying, speed, status]);

  useEffect(() => {
    const operationId = coordination?.operationId || "";
    if (!operationId || coordination?.releaseState !== "holding") return;

    const video = videoRef.current;
    if (!video) return;

    if (!playback?.hasVideo || !playback?.cameraId || !playback?.relPath) {
      const next = confirmedArchiveEmpty(playback) ? "empty" : playback?.lookupState === "error" ? "error" : "loading";
      setStatus(next);
      reportTileState(next, { reason: next === "empty" ? "operation-empty" : "archive-lookup" });
      return;
    }
    if (Number.isFinite(coordination?.targetMs) && Number.isFinite(playback.sourceEndMs)
        && !archiveSourceCovers(playback, coordination.targetMs)) {
      setStatus("loading");
      reportTileState("loading", { reason: "waiting-for-next-recording" });
      return;
    }

    const currentSource = currentSourceRef.current;
    const sameSourceReady =
      currentSource.playbackKey === (playback?.playbackKey || "") &&
      currentSource.relPath === (playback?.relPath || "") &&
      currentSource.cameraId === String(playback?.cameraId || "") &&
      video.currentSrc;

    if (!sameSourceReady || sourceRecoveryRef.current?.isLoading()) {
      setStatus("loading");
      reportTileState("loading", { reason: "operation-waiting-for-source" });
      sourceRecoveryRef.current?.ensureMedia({ targetTime: archiveTargetOffset(playback, coordination?.targetMs), playIntent: false });
      return;
    }

    prepareVideoAtTarget({
      targetTime: archiveTargetOffset(playback, coordination?.targetMs),
      playIntent: false,
      reason: "same-source-seek",
    });
  }, [coordination?.operationId, coordination?.releaseState, coordination?.targetMs, coordination?.bufferReserveSeconds, speed, playback?.cameraId, playback?.hasVideo, playback?.lookupState, playback?.offsetSec, playback?.playbackKey, playback?.relPath, reportTileState]);

  return (
    <div
      ref={wrapRef}
      className={`archiveVideoWrap ${compactCanvasRequested ? "compactVideoCanvasRequested" : ""} ${nativeVideoSuppressed ? "compactVideoCanvasActive" : ""}`}
      title={allowFullscreen ? "Двойной клик для полноэкранного режима" : undefined}
      data-highres-adaptive={nativeVideoSuppressed ? "true" : "false"}
      data-natural-resolution={`${naturalResolution.width}x${naturalResolution.height}`}
      data-frame-resolution-key={naturalResolution.frameSourceKey || ""}
      data-render-context="chronology"
      data-presentation-held={holding || heldFrame ? "true" : "false"}
      data-renderer={nativeVideoSuppressed ? "canvas" : "native"}
      data-render-mode={nativeVideoSuppressed ? canvasFrame.mode : "normal"}
      data-quality-tier={nativeVideoSuppressed ? canvasFrame.qualityTier : "normal"}
      data-downscale-ratio={canvasFrame.generation !== canvasGeneration || canvasFrame.ratio == null ? "" : canvasFrame.ratio.toFixed(4)}
      data-rendered-rect={`${viewerRect.width}x${viewerRect.height}`}
      data-decoded-resolution={`${naturalResolution.width}x${naturalResolution.height}`}
      data-source-resolution={`${naturalResolution.width}x${naturalResolution.height}`}
      data-ready-state={readyState}
      data-dimension-source={naturalResolution.source || "missing"}
      data-canvas-ready={nativeVideoSuppressed ? "true" : "false"}
      data-first-frame-drawn={canvasFrame.ready && canvasFrame.generation === canvasGeneration ? "true" : "false"}
      data-canvas-draw-error={canvasFrame.error || ""}
      data-canvas-generation={canvasGeneration}
      data-fullscreen={isFullscreen ? "true" : "false"}
      data-playback-status={status}
      data-playback-operation={coordination?.operationId || ""}
      data-playback-release-state={coordination?.releaseState || "released"}
      data-playback-offset-sec={String(Number(playback?.offsetSec || 0))}
      data-playback-key={playback?.playbackKey || ""}
      data-playback-rel-path={playback?.relPath || ""}
    >
      <VideoZoomPanSurface
        className="archiveVideoZoomSurface"
        context="chronology"
        sourceKey={playback?.playbackKey || "empty"}
        onDesktopDoubleClick={onDesktopDoubleClick}
        onTouchDoubleTap={onTouchDoubleTap}
        onZoomActiveChange={setZoomActive}
      >
        <video
          ref={videoRef}
          className={`archiveVideo ${placement ? "videoFramePlaced" : ""} ${nativeVideoSuppressed ? "nativeVideoSuppressed" : ""}`}
          style={placement}
          muted
          autoPlay={false}
          playsInline
          controls={false}
          preload="auto"
        />
        <canvas ref={heldFrameRef} className={`archiveHeldFrame${heldFrame ? " is-visible" : ""}${placement ? " videoFramePlaced" : ""}`}
          style={placement} aria-hidden="true" />
        <AdaptiveVideoCanvas
          videoRef={videoRef}
          active={compactCanvasRequested}
          plan={plan}
          placement={placement}
          holdRef={holdRef}
          holding={holding}
          legacy={renderState}
          generation={canvasGeneration}
          onFrameState={handleCanvasFrameState}
          className="archiveCompactVideoCanvas"
        />
      </VideoZoomPanSurface>

      {status === "loading" ? (
        <div className="archiveCenterHint" role="status"><span className="archiveLoadingSpinner" aria-hidden="true" />{text("Загрузка записи...")}</div>
      ) : null}
      {coordinatorHolding && coordination?.shouldResume && ["ready", "playing"].includes(status) ? (
        <div className="archiveGroupPause" role="status">⏸ {text("Ожидание других записей")}</div>
      ) : null}

      {status === "empty" ? (
        <div className="archiveCenterHint">{text(unavailableText)}</div>
      ) : null}

      {status === "error" ? (
        <div className="archiveCenterHint archiveCenterHintError">
          Не удалось воспроизвести запись
        </div>
      ) : null}

      {status === "unsupported" ? (
        <div className="archiveCenterHint archiveCenterHintError archiveCenterHintInteractive">
          <div>
            <div>Браузер не смог воспроизвести запись онлайн.</div>
            <a
              className="archiveDownloadLink"
              href="#download"
              onClick={(event) => {
                event.preventDefault();
                handleUnsupportedDownload();
              }}
            >
              Скачать запись
            </a>
          </div>
        </div>
      ) : null}
    </div>
  );
}
